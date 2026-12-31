-- 0063 — saved console views are taken out (sy-out-classic-views): their tables go, when empty.
--
-- sortyard.console_view and console_view_version (migration 0007) held the views a workspace
-- saved, and console_view_request (migration 0051) what it asked for. Only the API's view
-- operations read them. While the release before still serves, its classic views do not load;
-- its Home, Inbox, items and Settings, and the kernel, read none of the three. The tables are
-- locked, then checked: when any holds a row, all are left as they are, and named in a warning.
--
-- Reverses with the CREATE TABLEs of 0007 and 0051 (the tables held no rows).
DO $$
BEGIN
    LOCK TABLE sortyard.console_view, sortyard.console_view_version,
        sortyard.console_view_request IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM sortyard.console_view)
        OR EXISTS (SELECT 1 FROM sortyard.console_view_version)
        OR EXISTS (SELECT 1 FROM sortyard.console_view_request) THEN
        RAISE WARNING 'sortyard.console_view, console_view_version or console_view_request holds rows: left, not dropped';
        RETURN;
    END IF;
    DROP TABLE sortyard.console_view_request;
    DROP TABLE sortyard.console_view_version;
    DROP TABLE sortyard.console_view;
END
$$;
