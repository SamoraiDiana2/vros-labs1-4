-- Лабораторна робота 4, варіант 21: черга задач обробки і результати (сутність shifts).
-- Накочується окремим Job db-migrate-lab4 після базової схеми таблиці shifts.

CREATE TABLE IF NOT EXISTS tasks (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    record_id    BIGINT      NOT NULL REFERENCES shifts (id) ON DELETE CASCADE,
    status       TEXT        NOT NULL DEFAULT 'queued'
                             CHECK (status IN ('queued', 'running', 'done', 'failed')),
    seed         BIGINT      NOT NULL CHECK (seed >= 1 AND seed < 2147483648),
    attempts     INTEGER     NOT NULL DEFAULT 0,
    max_attempts INTEGER     NOT NULL DEFAULT 3,
    token        INTEGER     NOT NULL DEFAULT 0,
    lease_until  TIMESTAMPTZ,
    worker_id    TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at   TIMESTAMPTZ,
    finished_at  TIMESTAMPTZ,
    requeued_at  TIMESTAMPTZ
);

-- Під захоплення: WHERE status = 'queued' ORDER BY created_at LIMIT 1
CREATE INDEX IF NOT EXISTS idx_tasks_status_created
    ON tasks (status, created_at);

-- Під повернення задач зі спливлим lease (L = 15 с): WHERE status = 'running' AND lease_until < now()
CREATE INDEX IF NOT EXISTS idx_tasks_running_lease
    ON tasks (lease_until)
    WHERE status = 'running';

-- Під запити перевірки стану задач за record_id та сценарію Д3
CREATE INDEX IF NOT EXISTS idx_tasks_record_status
    ON tasks (record_id, status);

-- Вимога Д3: не більше однієї задачі в обробці на один record_id одночасно
CREATE UNIQUE INDEX IF NOT EXISTS uq_tasks_one_running_per_record
    ON tasks (record_id)
    WHERE status = 'running';

CREATE TABLE IF NOT EXISTS task_results (
    task_id    BIGINT      PRIMARY KEY REFERENCES tasks (id) ON DELETE CASCADE,
    token      INTEGER     NOT NULL,
    worker_id  TEXT        NOT NULL,
    result     JSONB       NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_task_results_task_id
    ON task_results (task_id);