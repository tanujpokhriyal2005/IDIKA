package api

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

// SeedTestFarmers loads test farmers for checking the KYC agent from a folder
// holding manifest.json and the Aadhaar photos it names. The folder is copied
// to the server by hand and is never in the repository (real Aadhaar photos).
// Running it again changes nothing: farmers with the same id are skipped.
//
// manifest.json:
//
//	{"surveyor": {"phone": "...", "name": "..."},
//	 "farmers": [{"id": "<uuid>", "name": "...", "mobile": "...", "district": "...", "otherDistrict": false,
//	              "photos": [{"file": "a.jpg", "kind": "aadhaar_front"}]}]}
type testSeed struct {
	Surveyor struct {
		Phone string `json:"phone"`
		Name  string `json:"name"`
	} `json:"surveyor"`
	Farmers []struct {
		ID            string `json:"id"`
		Name          string `json:"name"`
		Mobile        string `json:"mobile"`
		District      string `json:"district"`
		OtherDistrict bool   `json:"otherDistrict"`
		// Place: a typed place (like the app's "Type the place"), e.g. the address on the card.
		Place *struct {
			State, District, Block, Village string
		} `json:"place"`
		Photos []struct {
			File string `json:"file"`
			Kind string `json:"kind"`
		} `json:"photos"`
	} `json:"farmers"`
}

func SeedTestFarmers(ctx context.Context, db *pgxpool.Pool, uploadDir, dir string) (int, error) {
	raw, err := os.ReadFile(filepath.Join(dir, "manifest.json"))
	if err != nil {
		return 0, err
	}
	var m testSeed
	if err := json.Unmarshal(raw, &m); err != nil {
		return 0, err
	}
	if !validMobile(m.Surveyor.Phone) || m.Surveyor.Name == "" {
		return 0, errors.New("manifest: surveyor phone and name are needed")
	}
	var svID, svDistrict, svBlock string
	if err := db.QueryRow(ctx, `SELECT district, block FROM villages ORDER BY id LIMIT 1`).Scan(&svDistrict, &svBlock); err != nil {
		return 0, err
	}
	// Never turn a real surveyor into a test account: the phone must be new or already this test surveyor.
	var existingName string
	err = db.QueryRow(ctx, `SELECT id, name FROM surveyors WHERE phone=$1`, m.Surveyor.Phone).Scan(&svID, &existingName)
	switch {
	case errors.Is(err, pgx.ErrNoRows):
		if err := db.QueryRow(ctx, `INSERT INTO surveyors(phone, name, district, home_block, test_account) VALUES ($1,$2,$3,$4,true) RETURNING id`,
			m.Surveyor.Phone, m.Surveyor.Name, svDistrict, svBlock).Scan(&svID); err != nil {
			return 0, err
		}
	case err != nil:
		return 0, err
	case existingName != m.Surveyor.Name:
		return 0, fmt.Errorf("manifest: phone %s belongs to another surveyor", m.Surveyor.Phone)
	}
	added := 0
	for _, f := range m.Farmers {
		if !uuidRe.MatchString(f.ID) || len([]rune(strings.TrimSpace(f.Name))) < 3 || !validMobile(f.Mobile) {
			return added, fmt.Errorf("manifest: farmer %q needs an id, a name and a mobile", f.ID)
		}
		var exists bool
		db.QueryRow(ctx, `SELECT EXISTS(SELECT 1 FROM farmers WHERE id=$1)`, f.ID).Scan(&exists)
		if exists {
			continue
		}
		// A village in the district on the Aadhaar, or (to test a changed address) in another one.
		var vid int
		var err error
		if pl := f.Place; pl != nil {
			v, msg, verr := testVillage(ctx, db, pl.State, pl.District, pl.Block, pl.Village)
			if msg != "" {
				return added, fmt.Errorf("manifest: farmer %q place: %s", f.ID, msg)
			}
			if verr != nil {
				return added, verr
			}
			vid = v.ID
		} else {
			cmp := "="
			if f.OtherDistrict {
				cmp = "<>"
			}
			err = db.QueryRow(ctx, `SELECT id FROM villages WHERE lower(district) `+cmp+` lower($1) ORDER BY id LIMIT 1`, f.District).Scan(&vid)
			if errors.Is(err, pgx.ErrNoRows) {
				err = db.QueryRow(ctx, `SELECT id FROM villages ORDER BY id LIMIT 1`).Scan(&vid)
			}
			if err != nil {
				return added, err
			}
		}
		tx, err := db.Begin(ctx)
		if err != nil {
			return added, err
		}
		var num int
		if err := tx.QueryRow(ctx, `INSERT INTO farmer_numbers(number, surveyor_id) VALUES (nextval('farmer_number_seq'), $1) RETURNING number`, svID).Scan(&num); err != nil {
			tx.Rollback(ctx)
			return added, err
		}
		name := strings.Join(strings.Fields(f.Name), " ")
		if _, err := tx.Exec(ctx, `INSERT INTO farmers(id, number, code, surveyor_id, full_name, mobile, whatsapp_same, whatsapp, village_id, tree_interest,
				aadhaar_name_match, aadhaar_consent, status, submitted_at, is_test, farm_details)
			VALUES ($1,$2,$3,$4,$5,$6,true,$6,$7,true,true,true,'submitted',now(),true,
				'{"waterSources":["borewell"],"timberSpecies":["mahogany"],"fruitSpecies":["mango"],"timberPercent":40,"fruitPercent":60,"landUse":["farming"]}')`,
			f.ID, num, FarmerCode(num, name), svID, name, f.Mobile, vid); err != nil {
			tx.Rollback(ctx)
			return added, err
		}
		if _, err := tx.Exec(ctx, `INSERT INTO lands(id, farmer_id, idx, survey_no, area_ha, register_acres, owner_type, records_consent)
			VALUES (gen_random_uuid(), $1, 0, 'TEST', 0.5, 1, 'farmer', true)`, f.ID); err != nil {
			tx.Rollback(ctx)
			return added, err
		}
		for _, p := range f.Photos {
			if p.Kind != "aadhaar_front" && p.Kind != "aadhaar_back" {
				tx.Rollback(ctx)
				return added, fmt.Errorf("manifest: photo kind %q", p.Kind)
			}
			data, err := os.ReadFile(filepath.Join(dir, filepath.Base(p.File)))
			if err != nil {
				tx.Rollback(ctx)
				return added, err
			}
			sum := sha256.Sum256(data)
			var fileID string
			tx.QueryRow(ctx, `SELECT gen_random_uuid()::text`).Scan(&fileID)
			path := filepath.Join(uploadDir, fileID+".jpg")
			if err := os.WriteFile(path, data, 0o644); err != nil {
				tx.Rollback(ctx)
				return added, err
			}
			if _, err := tx.Exec(ctx, `INSERT INTO files(id, farmer_id, kind, path, mime, size_bytes, sha256, captured_at)
				VALUES ($1,$2,$3,$4,'image/jpeg',$5,$6,now())`, fileID, f.ID, p.Kind, path, len(data), hex.EncodeToString(sum[:])); err != nil {
				tx.Rollback(ctx)
				return added, err
			}
		}
		if err := tx.Commit(ctx); err != nil {
			return added, err
		}
		added++
	}
	return added, nil
}
