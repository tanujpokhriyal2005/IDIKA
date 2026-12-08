-- How the KYC agent checked the Aadhaar: 'qr' (the UIDAI-signed QR code) or
-- 'text' (V1: the printed name, district and state, read on our own server;
-- a signed QR, when there is one, is shown as a bonus).
ALTER TABLE farmer_kyc ADD COLUMN method text NOT NULL DEFAULT 'qr' CHECK (method IN ('qr', 'text'));
