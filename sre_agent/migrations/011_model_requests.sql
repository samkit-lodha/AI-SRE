-- How many requests each investigation sent to the language model, retries included, and how many of
-- them Bedrock turned away because the account was over its limit of requests a minute (docs/scale.md).
-- Empty for investigations from before Phase 4.
ALTER TABLE investigations ADD COLUMN model_requests integer, ADD COLUMN throttled_requests integer;
