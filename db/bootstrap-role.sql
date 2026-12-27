\set ON_ERROR_STOP on
\getenv runtime_password ITERA_RUNTIME_PASSWORD
CREATE ROLE itera_app LOGIN PASSWORD :'runtime_password';
