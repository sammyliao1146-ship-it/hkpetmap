-- Single MVCC snapshot for both version and results, even when no venues match.
WITH origin AS (
    SELECT ST_SetSRID(ST_MakePoint($1::float8,$2::float8),4326)::geography AS point
)
SELECT v.revision, candidate.place_id
FROM petmap.geo_version v
LEFT JOIN LATERAL (
    SELECT l.place_id
    FROM petmap.locations l, origin
    WHERE ($3::text='' OR l.category=$3)
      AND ST_DWithin(l.point,origin.point,$4::float8,false)
) candidate ON true
WHERE v.singleton AND v.revision=$5
