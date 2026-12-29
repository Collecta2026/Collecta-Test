-- For reference only: the app makes and updates these tables itself (upgrade.py).

CREATE TABLE approvals (
	id SERIAL NOT NULL,
	ts TIMESTAMP WITHOUT TIME ZONE,
	kind VARCHAR(40),
	status VARCHAR(20),
	requester VARCHAR(120),
	requester_id INTEGER,
	approver VARCHAR(120),
	decided_at TIMESTAMP WITHOUT TIME ZONE,
	customer_id INTEGER,
	summary VARCHAR(255),
	payload TEXT,
	reason VARCHAR(255),
	PRIMARY KEY (id)
);

CREATE INDEX ix_approvals_ts ON approvals (ts);

CREATE TABLE audit_log (
	id SERIAL NOT NULL,
	ts TIMESTAMP WITHOUT TIME ZONE,
	actor VARCHAR(120),
	action VARCHAR(60),
	target VARCHAR(120),
	detail TEXT,
	PRIMARY KEY (id)
);

CREATE INDEX ix_audit_log_ts ON audit_log (ts);

CREATE TABLE brand_assets (
	key VARCHAR(40) NOT NULL,
	mime VARCHAR(60),
	data BYTEA,
	updated_at TIMESTAMP WITHOUT TIME ZONE,
	PRIMARY KEY (key)
);

CREATE TABLE commission_targets (
	id SERIAL NOT NULL,
	controller VARCHAR(80) NOT NULL,
	currency VARCHAR(3) NOT NULL,
	bucket VARCHAR(20) NOT NULL,
	target_amount NUMERIC(16, 2),
	PRIMARY KEY (id),
	CONSTRAINT uq_target_ctrl_ccy_bucket UNIQUE (controller, currency, bucket)
);

CREATE INDEX ix_commission_targets_controller ON commission_targets (controller);

CREATE TABLE ledger_files (
	id SERIAL NOT NULL,
	kind VARCHAR(10) NOT NULL,
	filename VARCHAR(200),
	created_at TIMESTAMP WITHOUT TIME ZONE,
	created_by VARCHAR(120),
	note TEXT,
	data BYTEA,
	PRIMARY KEY (id)
);

CREATE INDEX ix_ledger_files_kind ON ledger_files (kind);

CREATE TABLE role_permissions (
	role VARCHAR(30) NOT NULL,
	capability VARCHAR(40) NOT NULL,
	allowed BOOLEAN,
	PRIMARY KEY (role, capability)
);

CREATE TABLE settings (
	key VARCHAR(50) NOT NULL,
	value TEXT,
	PRIMARY KEY (key)
);

CREATE TABLE trib_events (
	id INTEGER NOT NULL,
	kind VARCHAR(30) NOT NULL,
	data TEXT,
	result VARCHAR(300),
	attention BOOLEAN,
	received_at TIMESTAMP WITHOUT TIME ZONE,
	PRIMARY KEY (id)
);

CREATE INDEX ix_trib_events_attention ON trib_events (attention);

CREATE TABLE users (
	id SERIAL NOT NULL,
	username VARCHAR(80) NOT NULL,
	full_name VARCHAR(120),
	email VARCHAR(200),
	password_hash VARCHAR(255) NOT NULL,
	role VARCHAR(20),
	created_at TIMESTAMP WITHOUT TIME ZONE,
	PRIMARY KEY (id)
);

CREATE UNIQUE INDEX ix_users_username ON users (username);

CREATE TABLE customers (
	id SERIAL NOT NULL,
	cust_ref VARCHAR(20) NOT NULL,
	account_no VARCHAR(40),
	name VARCHAR(200) NOT NULL,
	currency VARCHAR(3) NOT NULL,
	contact_person VARCHAR(120),
	phone VARCHAR(40),
	email VARCHAR(120),
	address TEXT,
	credit_limit NUMERIC(16, 2),
	parts_credit_limit NUMERIC(16, 2),
	name_en VARCHAR(200),
	tax_id VARCHAR(30),
	trib_synced VARCHAR(64),
	clearance_override BOOLEAN,
	clearance_override_by VARCHAR(120),
	clearance_override_reason VARCHAR(300),
	clearance_override_at TIMESTAMP WITHOUT TIME ZONE,
	owner_id INTEGER,
	legal_status VARCHAR(12),
	legal_date DATE,
	legal_reason VARCHAR(300),
	legal_stage VARCHAR(50),
	provision_pct NUMERIC(5, 2),
	notes TEXT,
	created_at TIMESTAMP WITHOUT TIME ZONE,
	PRIMARY KEY (id),
	FOREIGN KEY(owner_id) REFERENCES users (id)
);

CREATE INDEX ix_customers_account_no ON customers (account_no);

CREATE UNIQUE INDEX ix_customers_cust_ref ON customers (cust_ref);

CREATE INDEX ix_customers_legal_status ON customers (legal_status);

CREATE INDEX ix_customers_name ON customers (name);

CREATE INDEX ix_customers_owner_id ON customers (owner_id);

CREATE TABLE account_credits (
	id SERIAL NOT NULL,
	customer_id INTEGER NOT NULL,
	account_type VARCHAR(10),
	currency VARCHAR(3) NOT NULL,
	balance NUMERIC(16, 2),
	updated_at TIMESTAMP WITHOUT TIME ZONE,
	PRIMARY KEY (id),
	FOREIGN KEY(customer_id) REFERENCES customers (id)
);

CREATE INDEX ix_account_credits_customer_id ON account_credits (customer_id);

CREATE TABLE call_tasks (
	id SERIAL NOT NULL,
	customer_id INTEGER NOT NULL,
	scheduled_for DATE NOT NULL,
	priority_score FLOAT,
	rank INTEGER,
	status VARCHAR(15),
	assigned_to VARCHAR(80),
	outcome VARCHAR(30),
	promise_amount NUMERIC(16, 2),
	promise_date DATE,
	notes VARCHAR(400),
	last_contact DATE,
	created_at TIMESTAMP WITHOUT TIME ZONE,
	completed_at TIMESTAMP WITHOUT TIME ZONE,
	PRIMARY KEY (id),
	FOREIGN KEY(customer_id) REFERENCES customers (id)
);

CREATE INDEX ix_call_tasks_customer_id ON call_tasks (customer_id);

CREATE INDEX ix_call_tasks_scheduled_for ON call_tasks (scheduled_for);

CREATE INDEX ix_call_tasks_status ON call_tasks (status);

CREATE TABLE machine_accounts (
	id SERIAL NOT NULL,
	code VARCHAR(40) NOT NULL,
	customer_id INTEGER NOT NULL,
	currency VARCHAR(3) NOT NULL,
	machine_model VARCHAR(120),
	serial_no VARCHAR(80),
	contract_ref VARCHAR(120),
	sold_on DATE,
	active BOOLEAN,
	notes VARCHAR(300),
	created_at TIMESTAMP WITHOUT TIME ZONE,
	trib_synced VARCHAR(64),
	PRIMARY KEY (id),
	FOREIGN KEY(customer_id) REFERENCES customers (id)
);

CREATE UNIQUE INDEX ix_machine_accounts_code ON machine_accounts (code);

CREATE INDEX ix_machine_accounts_customer_id ON machine_accounts (customer_id);

CREATE INDEX ix_machine_accounts_serial_no ON machine_accounts (serial_no);

CREATE TABLE reminders (
	id SERIAL NOT NULL,
	customer_id INTEGER NOT NULL,
	level INTEGER NOT NULL,
	currency VARCHAR(3),
	amount_overdue NUMERIC(16, 2),
	sent_on DATE,
	sent_by VARCHAR(80),
	notes VARCHAR(300),
	created_at TIMESTAMP WITHOUT TIME ZONE,
	PRIMARY KEY (id),
	FOREIGN KEY(customer_id) REFERENCES customers (id)
);

CREATE INDEX ix_reminders_customer_id ON reminders (customer_id);

CREATE TABLE call_notes (
	id SERIAL NOT NULL,
	customer_id INTEGER NOT NULL,
	call_task_id INTEGER,
	author VARCHAR(80),
	kind VARCHAR(20),
	text TEXT,
	created_at TIMESTAMP WITHOUT TIME ZONE,
	PRIMARY KEY (id),
	FOREIGN KEY(customer_id) REFERENCES customers (id),
	FOREIGN KEY(call_task_id) REFERENCES call_tasks (id)
);

CREATE INDEX ix_call_notes_created_at ON call_notes (created_at);

CREATE INDEX ix_call_notes_customer_id ON call_notes (customer_id);

CREATE TABLE instalments (
	id SERIAL NOT NULL,
	inst_id VARCHAR(30) NOT NULL,
	customer_id INTEGER NOT NULL,
	currency VARCHAR(3) NOT NULL,
	account_type VARCHAR(10),
	original_amount NUMERIC(16, 2) NOT NULL,
	due_date DATE,
	security VARCHAR(60),
	reference VARCHAR(200),
	date_raised DATE,
	description VARCHAR(300),
	orig_fx_rate NUMERIC(12, 4),
	state VARCHAR(12),
	converted_rate NUMERIC(12, 4),
	linked_id INTEGER,
	origin VARCHAR(12),
	agreement_ref VARCHAR(120),
	machine_id INTEGER,
	closed_on DATE,
	closed_amount NUMERIC(16, 2),
	trib_invoice VARCHAR(40),
	created_at TIMESTAMP WITHOUT TIME ZONE,
	PRIMARY KEY (id),
	FOREIGN KEY(customer_id) REFERENCES customers (id),
	FOREIGN KEY(machine_id) REFERENCES machine_accounts (id)
);

CREATE INDEX ix_instalments_account_type ON instalments (account_type);

CREATE INDEX ix_instalments_customer_id ON instalments (customer_id);

CREATE UNIQUE INDEX ix_instalments_inst_id ON instalments (inst_id);

CREATE INDEX ix_instalments_machine_id ON instalments (machine_id);

CREATE INDEX ix_instalments_state ON instalments (state);

CREATE INDEX ix_instalments_trib_invoice ON instalments (trib_invoice);

CREATE TABLE receipts (
	id SERIAL NOT NULL,
	number VARCHAR(40) NOT NULL,
	customer_id INTEGER NOT NULL,
	machine_id INTEGER,
	account_type VARCHAR(10),
	currency VARCHAR(3) NOT NULL,
	amount NUMERIC(16, 2) NOT NULL,
	method VARCHAR(30),
	received_on DATE NOT NULL,
	txn_ref VARCHAR(60),
	cheque_number VARCHAR(40),
	cheque_bank VARCHAR(120),
	cheque_due_date DATE,
	received_by VARCHAR(80),
	comments VARCHAR(300),
	origin VARCHAR(12),
	created_at TIMESTAMP WITHOUT TIME ZONE,
	reversed_on DATE,
	reversed_by VARCHAR(80),
	reverse_reason VARCHAR(200),
	reversed_at TIMESTAMP WITHOUT TIME ZONE,
	trib_status VARCHAR(12),
	trib_message VARCHAR(300),
	form_key VARCHAR(40),
	trib_key VARCHAR(60),
	PRIMARY KEY (id),
	FOREIGN KEY(customer_id) REFERENCES customers (id),
	FOREIGN KEY(machine_id) REFERENCES machine_accounts (id)
);

CREATE INDEX ix_receipts_cheque_number ON receipts (cheque_number);

CREATE INDEX ix_receipts_customer_id ON receipts (customer_id);

CREATE INDEX ix_receipts_form_key ON receipts (form_key);

CREATE UNIQUE INDEX ix_receipts_number ON receipts (number);

CREATE INDEX ix_receipts_received_on ON receipts (received_on);

CREATE INDEX ix_receipts_reversed_on ON receipts (reversed_on);

CREATE INDEX ix_receipts_trib_key ON receipts (trib_key);

CREATE INDEX ix_receipts_trib_status ON receipts (trib_status);

CREATE TABLE collections (
	id SERIAL NOT NULL,
	customer_id INTEGER NOT NULL,
	instalment_id INTEGER NOT NULL,
	txn_ref VARCHAR(60),
	amount NUMERIC(16, 2) NOT NULL,
	currency VARCHAR(3) NOT NULL,
	method VARCHAR(30),
	collected_on DATE,
	received_by VARCHAR(80),
	comments VARCHAR(300),
	bucket_at_collection VARCHAR(20),
	receipt_id INTEGER,
	applied_on DATE,
	reversed_on DATE,
	created_at TIMESTAMP WITHOUT TIME ZONE,
	PRIMARY KEY (id),
	FOREIGN KEY(customer_id) REFERENCES customers (id),
	FOREIGN KEY(instalment_id) REFERENCES instalments (id),
	FOREIGN KEY(receipt_id) REFERENCES receipts (id)
);

CREATE INDEX ix_collections_applied_on ON collections (applied_on);

CREATE INDEX ix_collections_customer_id ON collections (customer_id);

CREATE INDEX ix_collections_instalment_id ON collections (instalment_id);

CREATE INDEX ix_collections_receipt_id ON collections (receipt_id);

CREATE INDEX ix_collections_reversed_on ON collections (reversed_on);

CREATE TABLE guarantees (
	id SERIAL NOT NULL,
	customer_id INTEGER NOT NULL,
	instalment_id INTEGER,
	instrument VARCHAR(20),
	reference VARCHAR(120),
	bank VARCHAR(120),
	currency VARCHAR(3),
	amount NUMERIC(16, 2),
	due_date DATE,
	status VARCHAR(12),
	notes VARCHAR(300),
	created_at TIMESTAMP WITHOUT TIME ZONE,
	created_by VARCHAR(120),
	PRIMARY KEY (id),
	FOREIGN KEY(customer_id) REFERENCES customers (id),
	FOREIGN KEY(instalment_id) REFERENCES instalments (id)
);

CREATE INDEX ix_guarantees_customer_id ON guarantees (customer_id);

CREATE INDEX ix_guarantees_instalment_id ON guarantees (instalment_id);

CREATE INDEX ix_guarantees_status ON guarantees (status);
