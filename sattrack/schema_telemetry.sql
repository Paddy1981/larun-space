-- SatTrack — Customer Plug-and-Play Telemetry Ingest Schema
-- Idempotent migration for CloudNativePG PostGIS (PostgreSQL 16).

CREATE TABLE IF NOT EXISTS public.custom_telemetry_frames (
  id BIGSERIAL PRIMARY KEY,
  org_id UUID NOT NULL,
  sat_id TEXT NOT NULL,
  name TEXT NOT NULL,
  source_format TEXT NOT NULL DEFAULT 'json',
  recorded_at TIMESTAMPTZ NOT NULL,
  lat DOUBLE PRECISION,
  lon DOUBLE PRECISION,
  alt_km DOUBLE PRECISION,
  vel_km_s DOUBLE PRECISION,
  tle_line1 TEXT,
  tle_line2 TEXT,
  mode TEXT DEFAULT 'NOMINAL',
  adcs JSONB,
  rf JSONB,
  eps JSONB,
  thermal JSONB,
  propulsion JSONB,
  raw_payload JSONB,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_custom_telem_org_sat_time
  ON public.custom_telemetry_frames (org_id, sat_id, recorded_at DESC);

ALTER TABLE public.custom_telemetry_frames ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS custom_telemetry_org_isolation ON public.custom_telemetry_frames;
CREATE POLICY custom_telemetry_org_isolation ON public.custom_telemetry_frames
  USING (org_id = NULLIF(current_setting('app.current_org_id', true), '')::uuid)
  WITH CHECK (org_id = NULLIF(current_setting('app.current_org_id', true), '')::uuid);
