CREATE EXTENSION IF NOT EXISTS postgis;
CREATE SCHEMA IF NOT EXISTS petmap;

CREATE TABLE IF NOT EXISTS petmap.locations (
    place_id text PRIMARY KEY,
    category text NOT NULL,
    point geography(Point,4326) NOT NULL
);
CREATE INDEX IF NOT EXISTS location_gist ON petmap.locations USING gist(point);
CREATE TABLE IF NOT EXISTS petmap.geo_version (
    singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
    revision text NOT NULL,
    published_at timestamptz NOT NULL
);
