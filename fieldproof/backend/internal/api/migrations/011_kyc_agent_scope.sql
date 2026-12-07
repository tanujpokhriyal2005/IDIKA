-- Which farmers the KYC agent checks ('test' or 'all'), recorded at each
-- check-in, so the dashboard can say "the agent is checking this Aadhaar".
ALTER TABLE kyc_agent ADD COLUMN scope text NOT NULL DEFAULT 'test' CHECK (scope IN ('test', 'all'));
