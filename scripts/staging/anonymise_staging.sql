-- Anonymise personal and sensitive data in the STAGING database.
--
--   psql -v ON_ERROR_STOP=1 --single-transaction -d willypos_multitenant_staging -f anonymise_staging.sql
--
-- Kept as is, because migration testing needs them:
--   * All ids, foreign keys, dates, quantities and money amounts.
--   * Product, category, branch and location names. They are business data,
--     not personal data, and their real collisions matter for the per-business
--     uniqueness rules.
--   * Equality between e-mail addresses. Each address is replaced by a hash
--     of itself, so duplicates and uniqueness behave exactly as in production.
-- Everything that identifies or contacts a person, every credential, and
-- every free-text note is replaced.

DO $$
BEGIN
  IF current_database() NOT LIKE '%staging%' THEN
    RAISE EXCEPTION 'Refusing to anonymise %: not a staging database', current_database();
  END IF;
END $$;

CREATE OR REPLACE FUNCTION pg_temp.hmail(prefix text, email text) RETURNS text AS $$
  SELECT CASE WHEN coalesce(email, '') = '' THEN email
              ELSE prefix || '-' || left(md5(lower(trim(email))), 16) || '@staging.invalid' END
$$ LANGUAGE sql IMMUTABLE;

CREATE OR REPLACE FUNCTION pg_temp.blank(v text) RETURNS text AS $$
  SELECT CASE WHEN coalesce(v, '') = '' THEN v ELSE '[anonymised]' END
$$ LANGUAGE sql IMMUTABLE;

-- People and credentials -----------------------------------------------------
UPDATE "Accounts_user" SET
  email = pg_temp.hmail('user', email),
  username = 'user-' || id,
  first_name = 'User', last_name = id::text,
  phone = CASE WHEN phone IS NULL OR phone = '' THEN phone ELSE '0000000000' END,
  password = '!staging-unusable';
UPDATE "Accounts_usersecurity" SET
  two_factor_enabled = false, totp_secret = '', pending_totp_secret = '',
  recovery_code_hashes = '[]'::jsonb, last_totp_step = 0;
DELETE FROM authtoken_token;
DELETE FROM django_session;

UPDATE "Sales_customer" SET
  name = 'Customer ' || id, email = pg_temp.hmail('customer', email),
  phone = '0000000000', address = pg_temp.blank(address), city = pg_temp.blank(city),
  tax_id = pg_temp.blank(tax_id);
UPDATE "Inventory_supplier" SET
  name = 'Supplier ' || id, contact_person = pg_temp.blank(contact_person),
  email = pg_temp.hmail('supplier', email), phone = '0000000000', address = pg_temp.blank(address);

-- Business contact and payment details (names of branches are kept) --------
UPDATE "Core_companyprofile" SET
  email = pg_temp.hmail('business', email), phone = pg_temp.blank(phone),
  address = pg_temp.blank(address), city = pg_temp.blank(city),
  zimra_tin = pg_temp.blank(zimra_tin), local_authority_licence = pg_temp.blank(local_authority_licence),
  praz_registration_number = pg_temp.blank(praz_registration_number),
  payment_account_name = pg_temp.blank(payment_account_name), payment_bank = pg_temp.blank(payment_bank),
  payment_account_number = pg_temp.blank(payment_account_number), payment_phone = pg_temp.blank(payment_phone);
UPDATE "Core_branch" SET email = pg_temp.hmail('branch', email), phone = pg_temp.blank(phone),
  address = pg_temp.blank(address);
UPDATE "Inventory_location" SET address = pg_temp.blank(address);

-- Free text that may mention people -----------------------------------------
UPDATE "Sales_sale" SET notes = pg_temp.blank(notes);
UPDATE "Sales_quotation" SET notes = pg_temp.blank(notes);
UPDATE "Sales_invoice" SET notes = pg_temp.blank(notes), cancellation_reason = pg_temp.blank(cancellation_reason),
  rejection_reason = pg_temp.blank(rejection_reason);
-- detail is JSON (structured event data that may quote customer details).
UPDATE "Sales_invoicestatushistory" SET detail = '{}'::jsonb, reason = pg_temp.blank(reason);
UPDATE "Sales_layby" SET notes = pg_temp.blank(notes);
UPDATE "Sales_laybyrefund" SET reason = pg_temp.blank(reason);
UPDATE "Sales_return" SET notes = pg_temp.blank(notes), reason = pg_temp.blank(reason);
UPDATE "Sales_returnitem" SET reason = pg_temp.blank(reason);
UPDATE "Sales_dailyreconciliation" SET variance_note = pg_temp.blank(variance_note);
UPDATE "Inventory_purchase" SET notes = pg_temp.blank(notes);
UPDATE "Inventory_stockadjustment" SET notes = pg_temp.blank(notes), reason = pg_temp.blank(reason);
UPDATE "Inventory_stocktransaction" SET notes = pg_temp.blank(notes);
UPDATE "Expenses_expense" SET description = pg_temp.blank(description), review_note = pg_temp.blank(review_note);
UPDATE "Sync_stockconflict" SET note = pg_temp.blank(note);
UPDATE "Sync_syncoperation" SET payload = '{"anonymised": true}'::jsonb, error_message = pg_temp.blank(error_message);
UPDATE "Notifications_notification" SET title = pg_temp.blank(title), message = pg_temp.blank(message),
  payload = '{}'::jsonb;

-- Audit trail: keep which fields changed, drop the values -------------------
UPDATE "Core_auditlog" SET
  object_repr = model_label || ' #' || object_pk,
  changes = coalesce(
    (SELECT jsonb_object_agg(k, '{"from": "[anonymised]", "to": "[anonymised]"}'::jsonb)
       FROM jsonb_object_keys(CASE WHEN jsonb_typeof(changes) = 'object' THEN changes ELSE '{}'::jsonb END) AS k),
    '{}'::jsonb);

-- Devices and licences: no credential from production stays usable ----------
UPDATE "Sync_device" SET token_hash = '';
UPDATE licensing_license SET customer_name = 'Licence ' || id,
  customer_email = pg_temp.hmail('licence', customer_email), notes = pg_temp.blank(notes),
  license_payload = license_payload - 'customer_name' - 'customer_email';
UPDATE licensing_machine_registration SET machine_name = 'Machine ' || id;
UPDATE licensing_license_renewal_audit SET actor = pg_temp.blank(actor), reason = pg_temp.blank(reason);
