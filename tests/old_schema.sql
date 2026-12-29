-- The tables as version 1 made them (Postgres). Used to test the upgrade.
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

CREATE TABLE audit_log (
	id SERIAL NOT NULL, 
	ts TIMESTAMP WITHOUT TIME ZONE, 
	actor VARCHAR(120), 
	action VARCHAR(60), 
	target VARCHAR(120), 
	detail TEXT, 
	PRIMARY KEY (id)
);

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
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(customer_id) REFERENCES customers (id)
);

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
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(customer_id) REFERENCES customers (id), 
	FOREIGN KEY(instalment_id) REFERENCES instalments (id)
);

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
