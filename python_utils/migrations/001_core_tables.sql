-- Core tables required by python-utils subsystems (logging + push notifications)

CREATE TABLE IF NOT EXISTS logs (
    timestamp TEXT NOT NULL,
    level TEXT NOT NULL,
    calling_function TEXT NOT NULL,
    message TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS push (
    timestamp TEXT NOT NULL,
    token TEXT NOT NULL,
    user TEXT NOT NULL,
    ttl TEXT NOT NULL,
    message TEXT NOT NULL,
    title TEXT NOT NULL,
    failed TEXT NOT NULL
);
