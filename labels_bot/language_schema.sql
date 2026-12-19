-- Add one nullable preference column; no changes to existing order/ticket data.
ALTER TABLE public.label_announcement_users
ADD COLUMN IF NOT EXISTS language TEXT CHECK (language IN ('es', 'en'));
