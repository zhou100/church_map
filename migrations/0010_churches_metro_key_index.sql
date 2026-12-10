-- 0010: partial expression index for the crawl's metro join (#113).
--
-- churches_due_for_fetch, scripts/metro_coverage.py and
-- scripts/website_discovery_sample.py all read churches WHERE the website is
-- non-empty (~9.6k of ~135k rows) and join the metro seed on the normalised
-- state and city keys from backend/demand_priority.py (state_key_sql /
-- city_key_sql). The old (lower(city), lower(state)) index from 0003 matches
-- neither expression, so every call seq-scanned all of churches.
--
-- This index is partial on the same website predicate the queries use and keys
-- on the exact normalised expressions, so the planner can read only the rows
-- with a website, and the keys match without recomputation for any query that
-- filters or groups on them. tests/test_demand_priority.py asserts the two
-- expressions below are character-for-character what demand_priority emits;
-- change them together (a new migration drops and recreates this index).
--
-- Every function in the expressions is IMMUTABLE (regexp_replace, lower, upper,
-- btrim, chr, text ||), which an index expression requires. 0003's index stays:
-- the API's city/state lookups use it.
CREATE INDEX IF NOT EXISTS idx_churches_metro_key_with_website
    ON churches (
        (UPPER(BTRIM(regexp_replace(regexp_replace(state, ('[' || chr(8203) || chr(65279) || ']'), '', 'g'), ('[[:space:]' || chr(160) || chr(5760) || chr(8192) || chr(8193) || chr(8194) || chr(8195) || chr(8196) || chr(8197) || chr(8198) || chr(8199) || chr(8200) || chr(8201) || chr(8202) || chr(8232) || chr(8233) || chr(8239) || chr(8287) || chr(12288) || ']+'), ' ', 'g')))),
        (BTRIM(regexp_replace(regexp_replace(regexp_replace(LOWER(regexp_replace(regexp_replace(city, ('[' || chr(8203) || chr(65279) || ']'), '', 'g'), ('[[:space:]' || chr(160) || chr(5760) || chr(8192) || chr(8193) || chr(8194) || chr(8195) || chr(8196) || chr(8197) || chr(8198) || chr(8199) || chr(8200) || chr(8201) || chr(8202) || chr(8232) || chr(8233) || chr(8239) || chr(8287) || chr(12288) || ']+'), ' ', 'g')), '(^| )st(\. ?| )', '\1saint ', 'g'), '(^| )ft(\. ?| )', '\1fort ', 'g'), '(^| )mt(\. ?| )', '\1mount ', 'g')))
    )
    WHERE website IS NOT NULL AND website <> '';
