-- Test accounts and test farmers. Only a surveyor marked as a test account can
-- register a test farmer; a test farmer may skip the land record, water source
-- and boundary, is never counted in reports, and can't reach payment.
ALTER TABLE surveyors ADD COLUMN test_account boolean NOT NULL DEFAULT false;
ALTER TABLE farmers ADD COLUMN is_test boolean NOT NULL DEFAULT false;
CREATE INDEX farmers_test_idx ON farmers (is_test) WHERE is_test;

-- Who made a document decision: a person (reviewer_id) or an agent. An agent that
-- can't decide leaves the document New for a person, with its note.
ALTER TABLE farmer_docs ADD COLUMN agent text NOT NULL DEFAULT '' CHECK (agent IN ('', 'kyc'));
ALTER TABLE farmer_docs ADD COLUMN agent_note text NOT NULL DEFAULT '';
-- The agent's decision a person later confirmed or changed: approved / rejected / unsure.
ALTER TABLE farmer_docs ADD COLUMN agent_prev text NOT NULL DEFAULT '';
ALTER TABLE farmer_docs ADD COLUMN agent_prev_by text NOT NULL DEFAULT '';

ALTER TABLE doc_events ADD COLUMN agent text NOT NULL DEFAULT '';
ALTER TABLE doc_events DROP CONSTRAINT doc_events_event_check;
ALTER TABLE doc_events ADD CONSTRAINT doc_events_event_check
    CHECK (event IN ('approved', 'rejected', 'pending', 'reuploaded', 'checked'));

-- What the KYC agent read from the Aadhaar (its UIDAI-signed QR code). Only the
-- last 4 digits of the Aadhaar number are kept.
CREATE TABLE farmer_kyc (
    farmer_id     uuid PRIMARY KEY REFERENCES farmers(id) ON DELETE CASCADE,
    source        text NOT NULL CHECK (source IN ('secure_qr', 'old_qr', 'none')),
    signature_ok  boolean NOT NULL DEFAULT false,
    name_on_card  text NOT NULL DEFAULT '',
    district_on_card text NOT NULL DEFAULT '',
    place_on_card text NOT NULL DEFAULT '',
    state_on_card text NOT NULL DEFAULT '',
    birth         text NOT NULL DEFAULT '',
    gender        text NOT NULL DEFAULT '',
    last4         text NOT NULL DEFAULT '',
    name_score    real,
    result        text NOT NULL CHECK (result IN ('approved', 'rejected', 'unsure')),
    note          text NOT NULL DEFAULT '',
    file_ids      text[] NOT NULL DEFAULT '{}',
    checked_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX farmer_kyc_dup_idx ON farmer_kyc (last4, birth) WHERE last4 <> '';

-- A document a test farmer skipped shows as 'skipped' (never for the Aadhaar,
-- which is what the KYC check needs).
CREATE OR REPLACE VIEW farmer_doc_status AS
SELECT f.id AS farmer_id,
    COALESCE((SELECT d.status FROM farmer_docs d WHERE d.farmer_id = f.id AND d.doc = 'aadhaar'),
        CASE WHEN EXISTS (SELECT 1 FROM files x WHERE x.farmer_id = f.id AND x.kind IN ('aadhaar_front', 'aadhaar_back')) THEN 'new' ELSE 'missing' END) AS aadhaar,
    COALESCE((SELECT d.status FROM farmer_docs d WHERE d.farmer_id = f.id AND d.doc = 'land_record'),
        CASE WHEN EXISTS (SELECT 1 FROM files x WHERE x.farmer_id = f.id AND x.kind IN ('land_record', 'land_record_pdf')) THEN 'new'
             WHEN f.is_test THEN 'skipped' ELSE 'missing' END) AS land_record,
    COALESCE((SELECT d.status FROM farmer_docs d WHERE d.farmer_id = f.id AND d.doc = 'water_source'),
        CASE WHEN EXISTS (SELECT 1 FROM files x WHERE x.farmer_id = f.id AND x.kind = 'water_source') THEN 'new'
             WHEN f.is_test THEN 'skipped' ELSE 'missing' END) AS water_source,
    COALESCE((SELECT d.status FROM farmer_docs d WHERE d.farmer_id = f.id AND d.doc = 'boundary'),
        CASE WHEN EXISTS (SELECT 1 FROM boundaries b WHERE b.farmer_id = f.id AND b.status = 'active' AND b.purpose = 'onboarding') THEN 'new'
             WHEN f.is_test THEN 'skipped' ELSE 'missing' END) AS boundary
FROM farmers f;

-- A test farmer never opens payment or plantation, even with every document approved.
CREATE OR REPLACE VIEW farmer_plan_status AS
SELECT x.farmer_id, x.onboarding_ok,
    CASE WHEN NOT x.onboarding_ok AND x.pay IS NULL THEN 'locked' ELSE coalesce(x.pay, 'none') END AS payment,
    CASE
        WHEN NOT x.onboarding_ok OR x.pay IS DISTINCT FROM 'approved' THEN 'locked'
        WHEN pl.pre_boundary_id IS NULL THEN 'pre_walk'
        WHEN pl.land_change_status = 'waiting' THEN 'land_review'
        WHEN pl.land_change_status = 'pending' THEN 'land_fix'
        WHEN pl.short THEN 'short'
        WHEN pl.delivery_at IS NULL THEN 'delivery'
        WHEN pl.otp_verified_at IS NULL THEN 'otp'
        WHEN pl.planted_at IS NULL THEN 'planting'
        WHEN pl.post_boundary_id IS NULL THEN 'post_walk'
        WHEN pl.review_status = 'approved' THEN 'done'
        WHEN pl.review_status IN ('rejected', 'pending') THEN pl.review_status
        ELSE 'to_review'
    END AS plantation
FROM (
    SELECT f.id AS farmer_id,
        (f.status = 'submitted' AND NOT f.is_test AND ds.aadhaar = 'approved' AND ds.land_record = 'approved'
            AND ds.water_source = 'approved' AND ds.boundary = 'approved') AS onboarding_ok,
        p.status AS pay
    FROM farmers f JOIN farmer_doc_status ds ON ds.farmer_id = f.id LEFT JOIN payments p ON p.farmer_id = f.id
) x LEFT JOIN plantations pl ON pl.farmer_id = x.farmer_id;

-- The KYC agent's heartbeat, like the land check agent's.
CREATE TABLE kyc_agent (
    id      int PRIMARY KEY CHECK (id = 1),
    seen_at timestamptz NOT NULL
);
