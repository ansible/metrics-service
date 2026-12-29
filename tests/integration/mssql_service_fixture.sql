-- For the disposable pytest-mssql container only. Login passwords are sqlcmd variables.
SET NOCOUNT ON;
SELECT @@VERSION;
CREATE DATABASE metrics_service_ci COLLATE Latin1_General_100_CS_AS;
CREATE DATABASE metrics_controller_ci COLLATE Latin1_General_100_CS_AS;
GO
ALTER DATABASE metrics_service_ci SET READ_COMMITTED_SNAPSHOT ON;
ALTER DATABASE metrics_service_ci SET ENABLE_BROKER;
ALTER DATABASE metrics_controller_ci SET READ_COMMITTED_SNAPSHOT ON;

CREATE LOGIN metrics_ci_writer WITH PASSWORD = '$(METRICS_CI_WRITER_PASSWORD)';
CREATE LOGIN metrics_ci_reader WITH PASSWORD = '$(METRICS_CI_READER_PASSWORD)';
GO
USE metrics_service_ci;
CREATE USER metrics_ci_writer FOR LOGIN metrics_ci_writer;
ALTER ROLE db_owner ADD MEMBER metrics_ci_writer;
GO
USE metrics_controller_ci;
CREATE USER metrics_ci_reader FOR LOGIN metrics_ci_reader;
GRANT SELECT ON SCHEMA::dbo TO metrics_ci_reader;

-- Minimal Controller tables and columns used by the dashboard jobs collector.
CREATE TABLE django_content_type (id INT PRIMARY KEY, model NVARCHAR(100));
CREATE TABLE main_organization (id INT PRIMARY KEY, name NVARCHAR(512));
CREATE TABLE main_executionenvironment (id INT PRIMARY KEY, image NVARCHAR(512));
CREATE TABLE main_inventory (id INT PRIMARY KEY, name NVARCHAR(512));
CREATE TABLE main_unifiedjobtemplate (id BIGINT PRIMARY KEY, name NVARCHAR(512));
CREATE TABLE auth_user (id INT PRIMARY KEY, username NVARCHAR(150));
CREATE TABLE main_project (unifiedjobtemplate_ptr_id BIGINT PRIMARY KEY, scm_type NVARCHAR(32));
CREATE TABLE main_job (unifiedjob_ptr_id BIGINT PRIMARY KEY, inventory_id INT, project_id BIGINT, forks INT);
CREATE TABLE main_unifiedjob_labels (unifiedjob_id BIGINT, label_id INT);
CREATE TABLE main_jobhostsummary (job_id BIGINT);
CREATE TABLE conf_setting ([key] NVARCHAR(255) PRIMARY KEY, value NVARCHAR(MAX));
CREATE TABLE main_unifiedjob (
    id BIGINT PRIMARY KEY,
    polymorphic_ctype_id INT,
    organization_id INT,
    execution_environment_id INT,
    created DATETIME2,
    modified DATETIME2,
    name NVARCHAR(512),
    unified_job_template_id BIGINT,
    launch_type NVARCHAR(32),
    schedule_id INT,
    execution_node NVARCHAR(512),
    controller_node NVARCHAR(512),
    cancel_flag BIT,
    status NVARCHAR(25),
    failed BIT,
    started DATETIME2,
    finished DATETIME2,
    elapsed DECIMAL(15, 3),
    job_explanation NVARCHAR(MAX),
    instance_group_id INT,
    installed_collections NVARCHAR(MAX),
    ansible_version NVARCHAR(32),
    created_by_id INT
);

INSERT INTO conf_setting ([key], value) VALUES ('INSTALL_UUID', '"2f4be6ee-f81b-40cc-bd00-5d77e3206b54"');
INSERT INTO django_content_type (id, model) VALUES (1, 'job');
INSERT INTO main_organization (id, name) VALUES (1, 'Smoke test organization');
INSERT INTO main_unifiedjobtemplate (id, name) VALUES (13, 'Smoke test template');
INSERT INTO main_job (unifiedjob_ptr_id, forks) VALUES (40, 5), (41, 5), (42, 5);
INSERT INTO main_jobhostsummary (job_id) VALUES (41), (41);
INSERT INTO main_unifiedjob (
    id, polymorphic_ctype_id, organization_id, created, modified, name, unified_job_template_id,
    launch_type, cancel_flag, status, failed, started, finished, elapsed, installed_collections
) VALUES
    (40, 1, 1, '2025-12-31T23:58:59', '2025-12-31T23:59:59', 'Job before the window', 13,
     'manual', 0, 'successful', 0, '2025-12-31T23:58:59', '2025-12-31T23:59:59', 60, '{}'),
    (41, 1, 1, '2025-12-31T23:59:00', '2026-01-01T00:00:00', 'Smoke test job', 13,
     'manual', 0, 'successful', 0, '2025-12-31T23:59:00', '2026-01-01T00:00:00', 60, '{}'),
    (42, 1, 1, '2026-01-01T00:59:00', '2026-01-01T01:00:00', 'Job at the exclusive end', 13,
     'manual', 0, 'successful', 0, '2026-01-01T00:59:00', '2026-01-01T01:00:00', 60, '{}');
