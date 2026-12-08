package api

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func uploadPhoto(t *testing.T, c *client, fid, fileID, kind string) {
	t.Helper()
	var buf bytes.Buffer
	mw := multipart.NewWriter(&buf)
	mw.WriteField("id", fileID)
	mw.WriteField("kind", kind)
	mw.WriteField("capturedAt", "2026-12-01T10:00:00Z")
	fw, _ := mw.CreateFormFile("file", "a.jpg")
	fw.Write([]byte("\xff\xd8\xff fake jpeg " + fileID))
	mw.Close()
	req, _ := http.NewRequest("POST", c.base+"/v1/farmers/"+fid+"/files", &buf)
	req.Header.Set("Content-Type", mw.FormDataContentType())
	req.Header.Set("Authorization", "Bearer "+c.token)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != 201 {
		t.Fatalf("upload %s: %d", kind, resp.StatusCode)
	}
}

func agentDo(t *testing.T, base, method, path string, body, out any) int {
	t.Helper()
	var rd io.Reader
	if body != nil {
		b, _ := json.Marshal(body)
		rd = bytes.NewReader(b)
	}
	req, _ := http.NewRequest(method, base+path, rd)
	req.Header.Set("Content-Type", "application/json")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	data, _ := io.ReadAll(resp.Body)
	if out != nil && resp.StatusCode == 200 {
		if err := json.Unmarshal(data, out); err != nil {
			t.Fatalf("%s %s: %s", method, path, data)
		}
	}
	return resp.StatusCode
}

// Test farmers may skip the land record, water photo and boundary, only from a
// test account, never show in counts, and never reach payment. The KYC agent's
// decisions go through the same code as a person's.
func TestTestFarmersAndKYCAgent(t *testing.T) {
	base, db := dashServer(t)
	ctx := context.Background()
	agent := httptest.NewServer(New(db, Config{UploadDir: t.TempDir()}).AgentHandler())
	defer agent.Close()
	phone := login(t, base)
	admin := dashLogin(t, base, "admin", testAdminPassword)

	var vid int
	db.QueryRow(ctx, `SELECT id FROM villages WHERE name='Kurunda'`).Scan(&vid)
	landID := "0b1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
	fid := "7f1d8d7e-8a51-4b8e-9d3a-5b1a2c3d4e5f"
	farmer := FarmerIn{FullName: "Murugan K", Mobile: "9000000012", WhatsappSame: true, VillageID: vid, AadhaarConsent: true, IsTest: true,
		Lands: []LandIn{{ID: landID, SurveyNo: "12/1", AreaHa: 0.5, RegisterAcres: 1, OwnerType: "farmer", RecordsConsent: true}}}

	// A real surveyor account can't make a test farmer.
	if s := phone.do("PUT", "/v1/farmers/"+fid, farmer, nil); s != 403 {
		t.Fatalf("test farmer from a real account: %d", s)
	}
	var me Surveyor
	phone.do("GET", "/v1/me", nil, &me)
	if me.TestAccount {
		t.Fatal("account is a test account by default")
	}
	db.Exec(ctx, `UPDATE surveyors SET test_account=true WHERE phone='9876543210'`)
	phone.do("GET", "/v1/me", nil, &me)
	if !me.TestAccount {
		t.Fatal("test account not shown to the app")
	}
	var f FarmerOut
	if s := phone.do("PUT", "/v1/farmers/"+fid, farmer, &f); s != 201 || !f.IsTest {
		t.Fatalf("test farmer: %d %+v", s, f.IsTest)
	}
	// Test or not is fixed when the farmer is first saved.
	farmer.IsTest = false
	phone.do("PUT", "/v1/farmers/"+fid, farmer, &f)
	if !f.IsTest {
		t.Fatal("a test farmer became real")
	}
	uploadPhoto(t, phone, fid, "21111111-2222-4333-8444-555555555555", "aadhaar_front")
	uploadPhoto(t, phone, fid, "31111111-2222-4333-8444-555555555555", "aadhaar_back")
	details := FarmDetails{WaterSources: []string{"borewell"}, TimberPercent: 40, FruitPercent: 60, LandUse: []string{"cropland"}}
	// No boundary walked: allowed only for the test farmer.
	if s := phone.do("PUT", "/v1/farmers/"+fid+"/farm-details", details, nil); s != 200 {
		t.Fatalf("test farmer submit without boundary: %d", s)
	}
	realID := "8f1d8d7e-8a51-4b8e-9d3a-5b1a2c3d4e5f"
	real := farmer
	real.IsTest, real.Mobile = false, "9000000013"
	real.Lands = []LandIn{{ID: "0c1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d", SurveyNo: "12/2", AreaHa: 0.5, RegisterAcres: 1, OwnerType: "farmer"}}
	phone.do("PUT", "/v1/farmers/"+realID, real, nil)
	if s := phone.do("PUT", "/v1/farmers/"+realID+"/farm-details", details, nil); s != 409 {
		t.Fatalf("real farmer submitted without boundary: %d", s)
	}

	// A test account may type any place in India, for test farmers only.
	place := map[string]string{"state": "tamil nadu", "district": "Coimbatore District", "block": "Pollachi Taluk", "village": "Test  Ooru"}
	var tv Village
	if s := phone.do("POST", "/v1/places/test-village", place, &tv); s != 200 || tv.District != "Coimbatore" || tv.Block != "Pollachi" || tv.Name != "Test Ooru" {
		t.Fatalf("test place: %d %+v", s, tv)
	}
	var again Village
	place["village"] = "test ooru"
	if phone.do("POST", "/v1/places/test-village", place, &again); again.ID != tv.ID {
		t.Fatalf("same place twice: %+v %+v", tv, again)
	}
	if s := phone.do("POST", "/v1/places/test-village", map[string]string{"state": "Nowhere", "district": "A b", "block": "C d", "village": "E f"}, nil); s != 400 {
		t.Fatalf("bad state: %d", s)
	}
	moved := farmer
	moved.VillageID = tv.ID
	if s := phone.do("PUT", "/v1/farmers/"+realID, func() FarmerIn { x := real; x.VillageID = tv.ID; return x }(), nil); s != 400 {
		t.Fatalf("real farmer in a typed test place: %d", s)
	}
	moved.IsTest = true
	if s := phone.do("PUT", "/v1/farmers/"+fid, moved, nil); s != 200 {
		t.Fatalf("test farmer moved to a typed place: %d", s)
	}
	var vs []Village
	phone.do("GET", "/v1/places/villages?district=Coimbatore&block=Pollachi", nil, &vs)
	if len(vs) != 0 {
		t.Fatalf("typed test place offered to surveyors: %+v", vs)
	}
	db.Exec(ctx, `UPDATE surveyors SET test_account=false WHERE phone='9876543210'`)
	if s := phone.do("POST", "/v1/places/test-village", place, nil); s != 403 {
		t.Fatalf("real account typed a place: %d", s)
	}
	db.Exec(ctx, `UPDATE surveyors SET test_account=true WHERE phone='9876543210'`)
	// Put the test farmer back where the rest of this test expects it.
	moved.VillageID = vid
	phone.do("PUT", "/v1/farmers/"+fid, moved, nil)

	var st [4]string
	db.QueryRow(ctx, `SELECT aadhaar, land_record, water_source, boundary FROM farmer_doc_status WHERE farmer_id=$1`, fid).Scan(&st[0], &st[1], &st[2], &st[3])
	if st != [4]string{"new", "skipped", "skipped", "skipped"} {
		t.Fatalf("test farmer docs %v", st)
	}

	// The dashboard leaves test farmers out unless asked.
	var counts map[string]any
	admin.do("GET", "/v1/dash/counts", nil, &counts)
	all := admin.farmers("size=100")
	for _, x := range all.Items {
		if x.IsTest {
			t.Fatal("test farmer in the default list")
		}
	}
	with := admin.farmers("size=100&test=include")
	only := admin.farmers("test=only")
	if with.Total != all.Total+1 || int(counts["farmers"].(float64)) != all.Total || only.Total != 1 || !only.Items[0].IsTest || only.Items[0].Docs["boundary"] != "skipped" {
		t.Fatalf("lists: default %d, include %d, only %+v, counts %v", all.Total, with.Total, only, counts)
	}
	if s := admin.do("POST", "/v1/dash/farmers/"+fid+"/review", map[string]any{"decisions": map[string]any{"boundary": map[string]string{"decision": "approved"}}}, nil); s != 400 {
		t.Fatalf("skipped boundary approved: %d", s)
	}

	// The agent's queue: only test farmers unless scope=all.
	var q struct{ Jobs []KYCJob }
	agentDo(t, agent.URL, "GET", "/v1/agent/kyc/queue", nil, &q)
	if len(q.Jobs) != 1 || q.Jobs[0].FarmerID != fid || len(q.Jobs[0].FileIDs) != 2 {
		t.Fatalf("queue %+v", q.Jobs)
	}
	job := q.Jobs[0]
	// The agent has checked in: the dashboard says it is checking this Aadhaar.
	var checking DashFarmerDetail
	admin.do("GET", "/v1/dash/farmers/"+fid, nil, &checking)
	if row := admin.farmers("test=only"); !checking.KYCChecking || len(row.Items) == 0 || !row.Items[0].KYCChecking {
		t.Fatalf("agent checking not shown: detail %v", checking.KYCChecking)
	}
	if s := agentDo(t, agent.URL, "GET", "/v1/agent/files/"+job.FileIDs[0], nil, nil); s != 200 {
		t.Fatalf("agent file %d", s)
	}
	card := map[string]any{"source": "secure_qr", "signatureOk": true, "name": "K Murugan", "district": "Salem", "last4": "4821", "birth": "01-01-1970"}
	for name, body := range map[string]map[string]any{
		"unsigned approval": {"result": "approved", "fileIds": job.FileIDs, "card": map[string]any{"source": "secure_qr", "signatureOk": false}},
		"full number":       {"result": "unsure", "fileIds": job.FileIDs, "card": map[string]any{"source": "secure_qr", "last4": "123456789012"}},
		"reject no message": {"result": "rejected", "fileIds": job.FileIDs, "card": card},
		"pending":           {"result": "pending", "fileIds": job.FileIDs, "card": card},
	} {
		if s := agentDo(t, agent.URL, "POST", "/v1/agent/kyc/"+fid, body, nil); s != 400 {
			t.Fatalf("%s: %d", name, s)
		}
	}
	// V1 (method text) may approve or reject from the printed details; a rejection still needs a message.
	if s := agentDo(t, agent.URL, "POST", "/v1/agent/kyc/"+fid, map[string]any{"result": "rejected", "method": "text", "fileIds": job.FileIDs, "card": map[string]any{"source": "none"}}, nil); s != 400 {
		t.Fatalf("text reject without a message: %d", s)
	}
	if s := agentDo(t, agent.URL, "POST", "/v1/agent/kyc/"+fid, map[string]any{"result": "rejected", "fileIds": job.FileIDs, "message": "x", "card": map[string]any{"source": "none"}}, nil); s != 400 {
		t.Fatalf("qr-mode reject without signed QR: %d", s)
	}
	if s := agentDo(t, agent.URL, "POST", "/v1/agent/kyc/"+fid, map[string]any{"result": "approved", "method": "magic", "fileIds": job.FileIDs, "card": card}, nil); s != 400 {
		t.Fatalf("bad method: %d", s)
	}
	if s := agentDo(t, agent.URL, "POST", "/v1/agent/kyc/"+fid, map[string]any{"result": "approved", "fileIds": job.FileIDs[:1], "card": card}, nil); s != 409 {
		t.Fatalf("old photos accepted: %d", s)
	}
	// Unsure: stays New for a person, nothing to the surveyor.
	if s := agentDo(t, agent.URL, "POST", "/v1/agent/kyc/"+fid, map[string]any{"result": "unsure", "note": "Probable match (92%)", "fileIds": job.FileIDs, "card": card}, nil); s != 200 {
		t.Fatalf("unsure %d", s)
	}
	var d DashFarmerDetail
	admin.do("GET", "/v1/dash/farmers/"+fid, nil, &d)
	if a := d.Docs["aadhaar"]; a.Status != "new" || a.Agent != "kyc" || a.AgentNote != "Probable match (92%)" || d.KYC == nil || d.KYC.Last4 != "4821" || !d.IsTest || d.KYCChecking {
		t.Fatalf("after unsure: %+v %+v", a, d.KYC)
	}
	if h := d.History[len(d.History)-1]; h.Event != "checked" || h.By != "KYC agent" {
		t.Fatalf("history %+v", h)
	}
	agentDo(t, agent.URL, "GET", "/v1/agent/kyc/queue", nil, &q)
	if len(q.Jobs) != 0 {
		t.Fatal("checked farmer still in the queue")
	}
	if s := agentDo(t, agent.URL, "POST", "/v1/agent/kyc/"+fid, map[string]any{"result": "approved", "fileIds": job.FileIDs, "card": card}, nil); s != 409 {
		t.Fatalf("second answer accepted: %d", s)
	}
	// A person approves: the agent's decision is kept as "unsure".
	admin.do("POST", "/v1/dash/farmers/"+fid+"/review", map[string]any{"decisions": map[string]any{"aadhaar": map[string]string{"decision": "approved"}}}, nil)
	admin.do("GET", "/v1/dash/farmers/"+fid, nil, &d)
	if a := d.Docs["aadhaar"]; a.Status != "approved" || a.Agent != "" || a.AgentPrev != "unsure" || a.AgentPrevBy != "kyc" || !strings.Contains(a.Reviewer, "Admin") {
		t.Fatalf("after person: %+v", a)
	}
	// Test farmers never reach payment.
	var ok bool
	db.QueryRow(ctx, `SELECT onboarding_ok FROM farmer_plan_status WHERE farmer_id=$1`, fid).Scan(&ok)
	if ok {
		t.Fatal("test farmer can reach payment")
	}

	// New photos: the agent checks again; a clear mismatch goes back to the surveyor.
	uploadPhoto(t, phone, fid, "41111111-2222-4333-8444-555555555555", "aadhaar_front")
	agentDo(t, agent.URL, "GET", "/v1/agent/kyc/queue", nil, &q)
	if len(q.Jobs) != 1 || len(q.Jobs[0].FileIDs) != 3 {
		t.Fatalf("re-upload not queued: %+v", q.Jobs)
	}
	msg := "The name on the Aadhaar is different. Retake the Aadhaar of this farmer."
	if s := agentDo(t, agent.URL, "POST", "/v1/agent/kyc/"+fid, map[string]any{"result": "rejected", "note": "Name differs", "message": msg, "fileIds": q.Jobs[0].FileIDs, "card": card}, nil); s != 200 {
		t.Fatalf("reject %d", s)
	}
	var items []ActionItem
	phone.do("GET", "/v1/action-items", nil, &items)
	found := false
	for _, it := range items {
		if it.FarmerID == fid && it.Kind == "fix_aadhaar" && it.ReviewerName == "KYC agent" && it.Note == msg && it.Attention {
			found = true
		}
	}
	if !found {
		t.Fatalf("no task for the surveyor: %+v", items)
	}

	// The same Aadhaar on a second test farmer: never approved by the agent.
	fid2 := "9f1d8d7e-8a51-4b8e-9d3a-5b1a2c3d4e5f"
	twin := farmer
	twin.IsTest, twin.Mobile = true, "9000000014"
	twin.Lands = []LandIn{{ID: "0d1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d", SurveyNo: "12/3", AreaHa: 0.5, RegisterAcres: 1, OwnerType: "farmer"}}
	phone.do("PUT", "/v1/farmers/"+fid2, twin, nil)
	uploadPhoto(t, phone, fid2, "51111111-2222-4333-8444-555555555555", "aadhaar_front")
	phone.do("PUT", "/v1/farmers/"+fid2+"/farm-details", details, nil)
	agentDo(t, agent.URL, "GET", "/v1/agent/kyc/queue", nil, &q)
	var out map[string]any
	if len(q.Jobs) != 1 || agentDo(t, agent.URL, "POST", "/v1/agent/kyc/"+fid2, map[string]any{"result": "approved", "fileIds": q.Jobs[0].FileIDs, "card": card}, &out) != 200 || out["result"] != "unsure" {
		t.Fatalf("duplicate Aadhaar: %+v %v", q.Jobs, out)
	}
}
