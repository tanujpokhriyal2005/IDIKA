-- Each parcel's result is saved as soon as it is checked, so the report shows the
-- checked parcels while the rest are still being checked, and a check that was
-- stopped or restarted continues where it was instead of starting again.
CREATE TABLE land_check_parcels (
    check_id uuid NOT NULL REFERENCES land_checks(id) ON DELETE CASCADE,
    idx      int  NOT NULL,              -- order in the KML
    name     text NOT NULL DEFAULT '',
    verdict  text,                       -- NULL while it is being checked
    card     text,                       -- its part of the report (HTML, pictures inside)
    done_at  timestamptz,
    PRIMARY KEY (check_id, idx)
);
-- The report page around the parcels (styles, title, legend), with <!--SUMMARY--> and
-- <!--CARDS--> where the counts and the parcels go; set when a check starts.
ALTER TABLE land_checks ADD COLUMN shell text;
-- When the agent last moved forward on the check (a parcel's numbers, a picture, a
-- parcel done): the dashboard warns when this stops changing.
ALTER TABLE land_checks ADD COLUMN last_progress_at timestamptz;
-- Why a running check is slow, for the dashboard (e.g. Earth Engine's free quota is used up).
ALTER TABLE land_checks ADD COLUMN note text NOT NULL DEFAULT '';
