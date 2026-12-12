-- Read-only spot checks after anonymise_staging.sql. Every value must be 0.
SELECT 'users with a real e-mail' AS check, count(*) FROM "Accounts_user"
  WHERE email <> '' AND email NOT LIKE '%@staging.invalid'
UNION ALL SELECT 'users with a usable password', count(*) FROM "Accounts_user" WHERE password <> '!staging-unusable'
UNION ALL SELECT 'auth tokens', count(*) FROM authtoken_token
UNION ALL SELECT '2FA secrets', count(*) FROM "Accounts_usersecurity" WHERE totp_secret <> '' OR pending_totp_secret <> ''
UNION ALL SELECT 'customers with a real e-mail', count(*) FROM "Sales_customer"
  WHERE email <> '' AND email NOT LIKE '%@staging.invalid'
UNION ALL SELECT 'customers with a real name', count(*) FROM "Sales_customer" WHERE name NOT LIKE 'Customer %'
UNION ALL SELECT 'device credentials', count(*) FROM "Sync_device" WHERE token_hash <> ''
UNION ALL SELECT 'bank account numbers', count(*) FROM "Core_companyprofile"
  WHERE payment_account_number NOT IN ('', '[anonymised]');
