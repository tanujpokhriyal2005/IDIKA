package api

import (
	"errors"
	"net/http"
	"os"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
)

// KYC agent (kyc-agent/agent.py). It reads the Secure QR code on the Aadhaar
// photos offline, checks UIDAI's signature, and compares the name and place with
// what the surveyor entered. It works only through these routes, which are
// served on a separate port inside the server (never through Caddy), so it never
// touches the database and every decision goes through applyDocDecisions, the
// same code a person's decision goes through. Nothing here contacts the farmer.

// AgentHandler serves the agents' routes. Run it on a port only the agents can reach.
func (s *Server) AgentHandler() http.Handler {
	m := http.NewServeMux()
	m.HandleFunc("GET /v1/agent/kyc/queue", s.handleKYCQueue)
	m.HandleFunc("GET /v1/agent/files/{fid}", s.handleAgentFile)
	m.HandleFunc("POST /v1/agent/kyc/{id}", s.handleKYCDecision)
	return m
}

type KYCJob struct {
	FarmerID string   `json:"farmerId"`
	Code     string   `json:"code"`
	Name     string   `json:"name"`
	Village  string   `json:"village"`
	Block    string   `json:"block"`
	District string   `json:"district"`
	State    string   `json:"state"`
	IsTest   bool     `json:"isTest"`
	FileIDs  []string `json:"fileIds"` // Aadhaar photos, newest first
}

// aadhaarFiles: the farmer's current Aadhaar photos, as the agent must have seen them.
const aadhaarFilesSQL = `array(SELECT x.id::text FROM files x WHERE x.farmer_id=f.id AND x.kind IN ('aadhaar_front','aadhaar_back') ORDER BY x.created_at DESC, x.id)`

// handleKYCQueue: submitted farmers whose Aadhaar waits for a decision and that
// no agent has looked at yet. scope=all includes real farmers; otherwise only
// test farmers are checked.
func (s *Server) handleKYCQueue(w http.ResponseWriter, r *http.Request) {
	ctx := r.Context()
	all := r.URL.Query().Get("scope") == "all"
	limit, _ := strconv.Atoi(r.URL.Query().Get("limit"))
	if limit < 1 || limit > 50 {
		limit = 10
	}
	scope := "test"
	if all {
		scope = "all"
	}
	s.db.Exec(ctx, `INSERT INTO kyc_agent(id, seen_at, scope) VALUES (1, now(), $1) ON CONFLICT (id) DO UPDATE SET seen_at=now(), scope=$1`, scope)
	rows, err := s.db.Query(ctx, `
		SELECT f.id, f.code, f.full_name, v.name, v.block, v.district, coalesce(v.state, ''), f.is_test, `+aadhaarFilesSQL+`
		FROM farmers f JOIN villages v ON v.id=f.village_id JOIN farmer_doc_status ds ON ds.farmer_id=f.id
		WHERE f.status='submitted' AND ds.aadhaar='new' AND ($1 OR f.is_test)
			AND NOT EXISTS (SELECT 1 FROM farmer_docs d WHERE d.farmer_id=f.id AND d.doc='aadhaar' AND d.agent<>'')
		ORDER BY f.submitted_at, f.number LIMIT $2`, all, limit)
	if err != nil {
		writeErr(w, 500, "db", err.Error())
		return
	}
	jobs, err := pgx.CollectRows(rows, func(row pgx.CollectableRow) (KYCJob, error) {
		var j KYCJob
		err := row.Scan(&j.FarmerID, &j.Code, &j.Name, &j.Village, &j.Block, &j.District, &j.State, &j.IsTest, &j.FileIDs)
		return j, err
	})
	if err != nil {
		writeErr(w, 500, "db", err.Error())
		return
	}
	writeJSON(w, 200, map[string]any{"jobs": jobs})
}

// handleAgentFile: an Aadhaar photo, and nothing else.
func (s *Server) handleAgentFile(w http.ResponseWriter, r *http.Request) {
	fid := r.PathValue("fid")
	if !uuidRe.MatchString(fid) {
		writeErr(w, 404, "not_found", "File not found.")
		return
	}
	var path, mime string
	if err := s.db.QueryRow(r.Context(), `SELECT path, mime FROM files WHERE id=$1 AND kind IN ('aadhaar_front','aadhaar_back')`, fid).Scan(&path, &mime); err != nil {
		writeErr(w, 404, "not_found", "File not found.")
		return
	}
	f, err := os.Open(path)
	if err != nil {
		writeErr(w, 404, "not_found", "The file is missing on the server.")
		return
	}
	defer f.Close()
	w.Header().Set("Content-Type", mime)
	w.Header().Set("Cache-Control", "no-store")
	st, _ := f.Stat()
	http.ServeContent(w, r, "", st.ModTime(), f)
}

type KYCIn struct {
	Result  string   `json:"result"`  // approved | rejected | unsure
	Method  string   `json:"method"`  // qr (default): the signed QR decides | text (V1): the printed details decide, a signed QR is a bonus
	Note    string   `json:"note"`    // why, for reviewers
	Message string   `json:"message"` // to the surveyor, when rejected
	FileIDs []string `json:"fileIds"` // the photos the agent read
	Card    struct {
		Source      string   `json:"source"` // secure_qr | old_qr (not signed) | none
		SignatureOK bool     `json:"signatureOk"`
		Name        string   `json:"name"`
		District    string   `json:"district"`
		Place       string   `json:"place"`
		State       string   `json:"state"`
		Birth       string   `json:"birth"`
		Gender      string   `json:"gender"`
		Last4       string   `json:"last4"`
		NameScore   *float32 `json:"nameScore"`
	} `json:"card"`
}

var last4Re = regexp.MustCompile(`^[0-9]{4}$`)

func clip(s string, n int) string {
	s = strings.TrimSpace(s)
	if r := []rune(s); len(r) > n {
		return string(r[:n])
	}
	return s
}

func (s *Server) handleKYCDecision(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	ctx := r.Context()
	if !uuidRe.MatchString(id) {
		writeErr(w, 404, "not_found", "Farmer not found.")
		return
	}
	var in KYCIn
	if !readJSON(w, r, &in) {
		return
	}
	c := &in.Card
	c.Name, c.District, c.Place, c.State = clip(c.Name, 120), clip(c.District, 80), clip(c.Place, 120), clip(c.State, 60)
	c.Birth, c.Gender = clip(c.Birth, 20), clip(c.Gender, 10)
	in.Note, in.Message = clip(in.Note, 300), clip(in.Message, maxReviewMessage)
	switch {
	case in.Result != "approved" && in.Result != "rejected" && in.Result != "unsure":
		writeErr(w, 400, "bad_result", "result must be approved, rejected or unsure")
		return
	case in.Method != "" && in.Method != "qr" && in.Method != "text":
		writeErr(w, 400, "bad_method", "method must be qr or text")
		return
	case c.Source != "secure_qr" && c.Source != "old_qr" && c.Source != "none":
		writeErr(w, 400, "bad_source", "card.source must be secure_qr, old_qr or none")
		return
	case c.Last4 != "" && !last4Re.MatchString(c.Last4):
		writeErr(w, 400, "bad_last4", "card.last4 must be 4 digits") // never the full number
		return
	case in.Result == "rejected" && in.Method != "text" && !(c.Source == "secure_qr" && c.SignatureOK):
		// In QR mode only what UIDAI signed is trusted to send the surveyor back. In text
		// mode (V1) the agent rejects when the printed name or address clearly differs.
		writeErr(w, 400, "not_verified", "reject only from a QR code with a valid UIDAI signature, or with method text")
		return
	case in.Result == "approved" && in.Method != "text" && !(c.Source == "secure_qr" && c.SignatureOK):
		writeErr(w, 400, "not_verified", "approve only from a QR code with a valid UIDAI signature, or with method text")
		return
	case in.Result == "rejected" && in.Message == "":
		writeErr(w, 400, "no_message", "a rejection needs a message to the surveyor")
		return
	}

	tx, err := s.db.Begin(ctx)
	if err != nil {
		writeErr(w, 500, "db", err.Error())
		return
	}
	defer tx.Rollback(ctx)
	var surveyorID, status string
	var isTest, checked bool
	var files []string
	err = tx.QueryRow(ctx, `SELECT f.surveyor_id, f.is_test, ds.aadhaar,
			EXISTS (SELECT 1 FROM farmer_docs d WHERE d.farmer_id=f.id AND d.doc='aadhaar' AND d.agent<>''), `+aadhaarFilesSQL+`
		FROM farmers f JOIN farmer_doc_status ds ON ds.farmer_id=f.id WHERE f.id=$1 AND f.status='submitted' FOR UPDATE OF f`, id).
		Scan(&surveyorID, &isTest, &status, &checked, &files)
	if errors.Is(err, pgx.ErrNoRows) {
		writeErr(w, 404, "not_found", "Farmer not found.")
		return
	} else if err != nil {
		writeErr(w, 500, "db", err.Error())
		return
	}
	// A person decided meanwhile, or the surveyor sent new photos: the agent's
	// answer is out of date and is dropped.
	got := slices.Clone(in.FileIDs)
	slices.Sort(got)
	slices.Sort(files)
	if status != "new" || checked || !slices.Equal(got, files) {
		writeErr(w, 409, "stale", "The Aadhaar changed or was decided while the agent was checking it.")
		return
	}

	// The same Aadhaar on another farmer: a person must look.
	if in.Result == "approved" && c.Last4 != "" && c.Birth != "" {
		var other string
		err := tx.QueryRow(ctx, `SELECT f.code FROM farmer_kyc k JOIN farmers f ON f.id=k.farmer_id
			WHERE k.last4=$1 AND k.birth=$2 AND lower(k.name_on_card)=lower($3) AND k.farmer_id<>$4 AND f.is_test=$5 LIMIT 1`,
			c.Last4, c.Birth, c.Name, id, isTest).Scan(&other)
		if err == nil {
			in.Result, in.Note = "unsure", "Same Aadhaar as farmer "+other+" · a person checks"
		} else if !errors.Is(err, pgx.ErrNoRows) {
			writeErr(w, 500, "db", err.Error())
			return
		}
	}

	if in.Method == "" {
		in.Method = "qr"
	}
	if _, err := tx.Exec(ctx, `
		INSERT INTO farmer_kyc(farmer_id, source, signature_ok, name_on_card, district_on_card, place_on_card, state_on_card, birth, gender, last4, name_score, result, note, file_ids, checked_at, method)
		VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,now(),$15)
		ON CONFLICT (farmer_id) DO UPDATE SET source=EXCLUDED.source, signature_ok=EXCLUDED.signature_ok, name_on_card=EXCLUDED.name_on_card,
			district_on_card=EXCLUDED.district_on_card, place_on_card=EXCLUDED.place_on_card, state_on_card=EXCLUDED.state_on_card,
			birth=EXCLUDED.birth, gender=EXCLUDED.gender, last4=EXCLUDED.last4, name_score=EXCLUDED.name_score, result=EXCLUDED.result,
			note=EXCLUDED.note, file_ids=EXCLUDED.file_ids, checked_at=now(), method=EXCLUDED.method`,
		id, c.Source, c.SignatureOK, c.Name, c.District, c.Place, c.State, c.Birth, c.Gender, c.Last4, c.NameScore, in.Result, in.Note, files, in.Method); err != nil {
		writeErr(w, 500, "db", err.Error())
		return
	}
	tasks, err := applyDocDecisions(ctx, tx, id, surveyorID, agentDecider("kyc"),
		[]docDecision{{doc: "aadhaar", decision: in.Result, message: in.Message, note: in.Note}})
	if err != nil {
		writeErr(w, 500, "db", err.Error())
		return
	}
	if err := tx.Commit(ctx); err != nil {
		writeErr(w, 500, "db", err.Error())
		return
	}
	writeJSON(w, 200, map[string]any{"result": in.Result, "tasksSent": tasks, "at": time.Now()})
}
