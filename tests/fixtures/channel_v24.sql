BEGIN TRANSACTION;
CREATE TABLE bindings (
                    binding_id TEXT PRIMARY KEY,
                    scope_key TEXT NOT NULL REFERENCES scopes(scope_key),
                    project_alias TEXT NOT NULL,
                    native_thread_id TEXT UNIQUE,
                    model_id TEXT,
                    effort_id TEXT,
                    service_tier_id TEXT,
                    settings_revision INTEGER NOT NULL DEFAULT 1
                        CHECK(settings_revision >= 1),
                    message_context_mode TEXT NOT NULL DEFAULT 'current-only'
                        CHECK(
                            message_context_mode IN ('current-only', 'catch-up')
                        ),
                    context_anchor_message_id TEXT,
                    context_anchor_create_time_ms INTEGER,
                    context_revision INTEGER NOT NULL DEFAULT 1
                        CHECK(
                            typeof(context_revision) = 'integer'
                            AND context_revision >= 1
                        ),
                    task_reactions_enabled INTEGER NOT NULL DEFAULT 0
                        CHECK(
                            typeof(task_reactions_enabled) = 'integer'
                            AND task_reactions_enabled IN (0, 1)
                        ),
                    progress_card_enabled INTEGER NOT NULL DEFAULT 0
                        CHECK(
                            typeof(progress_card_enabled) = 'integer'
                            AND progress_card_enabled IN (0, 1)
                        ),
                    completion_mention_enabled INTEGER NOT NULL DEFAULT 1
                        CHECK(
                            typeof(completion_mention_enabled) = 'integer'
                            AND completion_mention_enabled IN (0, 1)
                        ),
                    feedback_revision INTEGER NOT NULL DEFAULT 1
                        CHECK(
                            typeof(feedback_revision) = 'integer'
                            AND feedback_revision >= 1
                        ),
                    creator_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    activated_at TEXT NOT NULL,
                    ever_activated INTEGER NOT NULL DEFAULT 1
                        CHECK(ever_activated IN (0, 1)), working_cwd TEXT CHECK(working_cwd IS NULL OR length(working_cwd) > 0), worktree_id TEXT CHECK(worktree_id IS NULL OR (length(worktree_id) > 0 AND working_cwd IS NOT NULL)), progress_card_settings_json TEXT NOT NULL DEFAULT '{"show_commentary":true,"show_operations":true,"show_plan":true,"commentary_limit":4,"operation_limit":8,"commentary_max_chars":160,"operation_max_chars":120,"organization":"content"}' CHECK(typeof(progress_card_settings_json) = 'text'), process_enabled INTEGER NOT NULL DEFAULT 1 CHECK(typeof(process_enabled) = 'integer' AND process_enabled IN (0, 1)),
                    CHECK(
                        (
                            model_id IS NULL
                            AND effort_id IS NULL
                            AND service_tier_id IS NULL
                        ) OR (
                            model_id IS NOT NULL
                            AND effort_id IS NOT NULL
                            AND service_tier_id IS NOT NULL
                        )
                    ),
                    CHECK(
                        (
                            message_context_mode = 'current-only'
                            AND context_anchor_message_id IS NULL
                            AND context_anchor_create_time_ms IS NULL
                        ) OR (
                            message_context_mode = 'catch-up'
                            AND context_anchor_message_id IS NOT NULL
                            AND length(context_anchor_message_id) > 0
                            AND context_anchor_create_time_ms IS NOT NULL
                            AND typeof(context_anchor_create_time_ms) = 'integer'
                            AND context_anchor_create_time_ms > 0
                        )
                    )
                );
INSERT INTO "bindings" VALUES('binding','scope','work','native-thread',NULL,NULL,NULL,7,'catch-up','om_before',1780000000000,5,0,0,1,3,'user','2026-09-27','2026-09-28',1,'/tmp/managed/shared/src','worktree-shared','{"show_commentary":true,"show_operations":true,"show_plan":true,"commentary_limit":4,"operation_limit":8,"commentary_max_chars":160,"operation_max_chars":120,"organization":"content"}',1);
INSERT INTO "bindings" VALUES('lazy-worktree-binding','scope','work',NULL,NULL,NULL,NULL,1,'current-only',NULL,NULL,1,0,0,1,1,'user','2026-10-19','2026-10-19',1,'/tmp/managed/shared/src','worktree-shared','null',1);
CREATE TABLE dedup_keys (
                    dedup_key TEXT PRIMARY KEY,
                    expires_at REAL NOT NULL
                );
INSERT INTO "dedup_keys" VALUES('message',2000000000.0);
CREATE TABLE managed_worktrees (
        worktree_id TEXT PRIMARY KEY CHECK(length(worktree_id) > 0),
        project_alias TEXT NOT NULL CHECK(length(project_alias) > 0),
        project_generation INTEGER NOT NULL
            CHECK(typeof(project_generation) = 'integer' AND project_generation >= 1),
        root TEXT NOT NULL UNIQUE CHECK(length(root) > 0),
        cwd TEXT NOT NULL UNIQUE CHECK(length(cwd) > 0),
        common_dir TEXT NOT NULL CHECK(length(common_dir) > 0),
        git_dir TEXT, identity_token TEXT, origin_binding_id TEXT,
        creation_state TEXT NOT NULL CHECK(creation_state IN ('creating', 'ready', 'unknown')),
        revision INTEGER NOT NULL DEFAULT 1 CHECK(typeof(revision) = 'integer' AND revision >= 1),
        created_at TEXT NOT NULL,
        CHECK(creation_state != 'ready' OR
            (git_dir IS NOT NULL AND length(git_dir) > 0
             AND identity_token IS NOT NULL AND length(identity_token) > 0))
    );
INSERT INTO "managed_worktrees" VALUES('worktree-shared','work',1,'/tmp/managed/shared','/tmp/managed/shared/src','/tmp/project/.git','/tmp/project/.git/worktrees/shared','root:1:2/gitdir:3:4','binding','ready',2,'2026-10-19T01:00:00+00:00');
INSERT INTO "managed_worktrees" VALUES('worktree-unknown','removed-project',2,'/tmp/managed/unknown','/tmp/managed/unknown','/tmp/removed-project/.git',NULL,NULL,NULL,'unknown',1,'2026-10-19T01:01:00+00:00');
CREATE TABLE projects (
                        alias TEXT PRIMARY KEY,
                        cwd TEXT NOT NULL,
                        enabled INTEGER NOT NULL CHECK(enabled IN (0, 1)),
                        deleted INTEGER NOT NULL DEFAULT 0
                            CHECK(typeof(deleted) = 'integer' AND deleted IN (0, 1)),
                        revision INTEGER NOT NULL CHECK(revision >= 1),
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    , generation INTEGER NOT NULL DEFAULT 1 CHECK(typeof(generation) = 'integer' AND generation >= 1));
INSERT INTO "projects" VALUES('work','/workspace',1,0,2,'2026-09-27','2026-09-28',1);
CREATE TABLE schedule_plans (
        plan_id TEXT PRIMARY KEY, revision INTEGER NOT NULL CHECK(revision >= 1),
        name TEXT NOT NULL, instructions TEXT NOT NULL, project_alias TEXT NOT NULL,
        app_id TEXT NOT NULL, chat_id TEXT NOT NULL, schedule_json TEXT,
        enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), next_due_at REAL,
        processed_through REAL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
        source TEXT NOT NULL, deleted INTEGER NOT NULL DEFAULT 0 CHECK(deleted IN (0,1)),
        session_settings_json TEXT,
        target_kind TEXT NOT NULL DEFAULT 'new_topic' CHECK(target_kind IN ('new_topic','binding')),
        target_binding_id TEXT, workspace_json TEXT, auto_archive INTEGER NOT NULL DEFAULT 0 CHECK(typeof(auto_archive) = 'integer' AND auto_archive IN (0,1) AND (auto_archive = 0 OR (target_kind = 'new_topic' AND deleted = 0))),
        CHECK((target_kind = 'new_topic' AND target_binding_id IS NULL) OR
              (target_kind = 'binding' AND target_binding_id IS NOT NULL AND session_settings_json IS NULL)),
        CHECK(deleted = 0 OR (enabled = 0 AND instructions = '' AND schedule_json IS NULL))
    );
INSERT INTO "schedule_plans" VALUES('plan-topic',1,'Topic plan','Saved plan instructions','work','app','chat','{"kind":"interval","timezone":"UTC","every_minutes":1,"anchor":100}',0,NULL,NULL,1.0,2.0,'admin',0,'{"turn_settings":null,"reaction_pulse_enabled":false,"progress_card_enabled":true,"completion_mention_enabled":true,"message_context_mode":"catch-up","progress_card_settings":null,"process_enabled":true}','new_topic',NULL,'{"mode":"project"}',1);
INSERT INTO "schedule_plans" VALUES('plan-binding',2,'Binding plan','Saved binding instructions','work','app','chat','{"kind":"interval","timezone":"UTC","every_minutes":1,"anchor":100}',0,NULL,NULL,1.0,2.0,'admin',0,NULL,'binding','binding',NULL,0);
INSERT INTO "schedule_plans" VALUES('deleted-new_topic',4,'','','removed-project','app','chat',NULL,0,NULL,NULL,10.0,11.0,'',1,NULL,'new_topic',NULL,NULL,0);
INSERT INTO "schedule_plans" VALUES('deleted-binding',4,'','','removed-project','app','chat',NULL,0,NULL,NULL,10.0,11.0,'',1,NULL,'binding','removed-binding',NULL,0);
CREATE TABLE schedule_requests (
        request_id TEXT PRIMARY KEY, operation TEXT NOT NULL, payload_digest TEXT NOT NULL,
        plan_id TEXT NOT NULL, revision INTEGER NOT NULL, expires_at REAL NOT NULL,
        run_id TEXT
    );
INSERT INTO "schedule_requests" VALUES('request','run_now','digest','plan-binding',2,2000000000.0,'run-binding');
CREATE TABLE schedule_runs (
        run_id TEXT PRIMARY KEY, plan_id TEXT NOT NULL REFERENCES schedule_plans(plan_id),
        plan_revision INTEGER NOT NULL, due_at REAL NOT NULL,
        project_alias TEXT NOT NULL, app_id TEXT NOT NULL, chat_id TEXT NOT NULL,
        phase TEXT NOT NULL CHECK(phase IN ('claimed','publishing_topic','binding_ready','starting_turn','handed_off','released')),
        barrier TEXT NOT NULL CHECK(barrier IN ('held','unknown','released')),
        root_uuid TEXT NOT NULL UNIQUE, seed_uuid TEXT NOT NULL UNIQUE,
        root_message_id TEXT, topic_id TEXT, origin_message_id TEXT,
        binding_id TEXT, initial_turn_id TEXT, error_code TEXT, delivery_state TEXT,
        created_at REAL NOT NULL, updated_at REAL NOT NULL,
        missed_from REAL, missed_count INTEGER NOT NULL DEFAULT 0,
        binding_removed INTEGER NOT NULL DEFAULT 0 CHECK(binding_removed IN (0,1)),
        trigger_source TEXT NOT NULL DEFAULT 'scheduled' CHECK(trigger_source IN ('scheduled','manual')),
        target_kind TEXT NOT NULL DEFAULT 'new_topic' CHECK(target_kind IN ('new_topic','binding')),
        disposition TEXT CHECK(disposition IN ('started','steered')), worktree_id TEXT CHECK(worktree_id IS NULL OR (target_kind = 'new_topic' AND length(worktree_id) > 0)), self_reported_outcome TEXT CHECK (self_reported_outcome IS NULL OR (
    typeof(self_reported_outcome) = 'text'
    AND self_reported_outcome IN ('succeeded', 'failed')
    AND target_kind = 'new_topic'
    AND binding_id IS NOT NULL AND length(binding_id) > 0)),
        CHECK(target_kind = 'new_topic' OR binding_id IS NOT NULL),
        CHECK(disposition IS NULL OR (target_kind = 'binding' AND initial_turn_id IS NOT NULL AND barrier = 'released'))
    );
INSERT INTO "schedule_runs" VALUES('run-topic','plan-topic',1,5.0,'work','app','chat','handed_off','released','root-uuid-1','seed-uuid-1',NULL,NULL,NULL,'binding','turn-1',NULL,NULL,5.0,6.0,NULL,0,0,'scheduled','new_topic',NULL,NULL,'succeeded');
INSERT INTO "schedule_runs" VALUES('run-binding','plan-binding',2,8.0,'work','app','chat','released','released','root-uuid-2','seed-uuid-2',NULL,NULL,NULL,'binding','turn-2',NULL,NULL,8.0,9.0,NULL,0,0,'scheduled','binding','steered',NULL,NULL);
INSERT INTO "schedule_runs" VALUES('deleted-history','deleted-new_topic',2,10.0,'removed-project','app','chat','released','released','root-deleted','seed-deleted',NULL,NULL,NULL,'removed-binding','old-turn',NULL,NULL,10.0,11.0,NULL,0,0,'scheduled','new_topic',NULL,NULL,NULL);
CREATE TABLE schema_version (version INTEGER NOT NULL);
INSERT INTO "schema_version" VALUES(24);
CREATE TABLE scopes (
                    scope_key TEXT PRIMARY KEY,
                    app_id TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    topic_id TEXT,
                    active_binding_id TEXT,
                    updated_at TEXT NOT NULL
                );
INSERT INTO "scopes" VALUES('scope','app','chat','group',NULL,'binding','2026-09-28');
CREATE TABLE session_defaults (
        id TEXT PRIMARY KEY,
        app_id TEXT NOT NULL CHECK(length(app_id) > 0),
        kind TEXT NOT NULL CHECK(kind IN ('chat', 'group_name')),
        chat_id TEXT, keyword TEXT,
        project TEXT NOT NULL CHECK(length(project) > 0),
        session_settings_json TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK(typeof(revision) = 'integer' AND revision >= 1),
        position INTEGER, workspace_json TEXT NOT NULL DEFAULT '{"mode":"project"}',
        CHECK((kind = 'chat' AND chat_id IS NOT NULL AND length(chat_id) > 0
            AND keyword IS NULL AND position IS NULL) OR
            (kind = 'group_name' AND chat_id IS NULL AND keyword IS NOT NULL
            AND length(trim(keyword)) > 0 AND typeof(position) = 'integer' AND position >= 0))
    );
INSERT INTO "session_defaults" VALUES('default-chat','app','chat','chat',NULL,'work','{"turn_settings":{"model_id":"model","effort_id":"high","service_tier_id":"priority"},"reaction_pulse_enabled":true,"progress_card_enabled":true,"completion_mention_enabled":true,"message_context_mode":"catch-up","progress_card_settings":{"show_commentary":true,"show_operations":true,"show_plan":true,"commentary_limit":4,"operation_limit":8,"commentary_max_chars":160,"operation_max_chars":120,"organization":"content"},"process_enabled":true}',3,NULL,'{"mode":"existing","worktree_id":"worktree-shared"}');
INSERT INTO "session_defaults" VALUES('default-group','app','group_name',NULL,'Work','work','{"turn_settings":null,"reaction_pulse_enabled":false,"progress_card_enabled":true,"completion_mention_enabled":true,"message_context_mode":"current-only","progress_card_settings":{"show_commentary":true,"show_operations":true,"show_plan":true,"commentary_limit":4,"operation_limit":8,"commentary_max_chars":160,"operation_max_chars":120,"organization":"content"},"process_enabled":true}',1,0,'{"mode":"new","ref":"refs/heads/main"}');
CREATE TABLE session_defaults_order (
        app_id TEXT PRIMARY KEY CHECK(length(app_id) > 0),
        revision INTEGER NOT NULL CHECK(typeof(revision) = 'integer' AND revision >= 1)
    );
INSERT INTO "session_defaults_order" VALUES('app',4);
CREATE TABLE side_topics (
                    side_id TEXT PRIMARY KEY,
                    app_id TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    topic_id TEXT,
                    root_message_id TEXT,
                    source_message_id TEXT NOT NULL,
                    parent_binding_id TEXT NOT NULL,
                    creator_id TEXT NOT NULL,
                    requires_mention INTEGER NOT NULL
                        CHECK(requires_mention IN (0, 1)),
                    state TEXT NOT NULL
                        CHECK(state IN ('creating', 'open', 'closed', 'expired', 'failed')),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(app_id, source_message_id)
                );
INSERT INTO "side_topics" VALUES('side','app','chat','side-topic','side-root','source-message','binding','user',1,'closed','2026-09-27','2026-09-28');
CREATE TABLE work_item_labels (
    item_id INTEGER NOT NULL REFERENCES work_items(item_id) CHECK(typeof(item_id)='integer'),
    label_key TEXT NOT NULL CHECK(typeof(label_key)='text' AND length(label_key)>0),
    spelling TEXT NOT NULL CHECK(typeof(spelling)='text' AND length(spelling) BETWEEN 1 AND 40),
    PRIMARY KEY(item_id,label_key)
);
INSERT INTO "work_item_labels" VALUES(3,'trial','Trial');
CREATE TABLE work_item_relations (
        source_item_id INTEGER NOT NULL REFERENCES work_items(item_id) CHECK(typeof(source_item_id)='integer'),
        target_item_id INTEGER NOT NULL REFERENCES work_items(item_id) CHECK(typeof(target_item_id)='integer'),
        type TEXT NOT NULL CHECK(typeof(type)='text' AND type IN ('part_of','depends_on','related_to')),
        note TEXT CHECK(note IS NULL OR (typeof(note)='text' AND length(note) BETWEEN 1 AND 120)),
        created_at TEXT NOT NULL CHECK(typeof(created_at)='text'),
        PRIMARY KEY(source_item_id,target_item_id,type),
        CHECK(source_item_id != target_item_id),
        CHECK(type != 'related_to' OR source_item_id < target_item_id)
    );
CREATE TABLE work_item_sessions (
        item_id INTEGER NOT NULL REFERENCES work_items(item_id) CHECK(typeof(item_id)='integer'),
        binding_id TEXT NOT NULL REFERENCES bindings(binding_id) CHECK(typeof(binding_id)='text'),
        created_at TEXT NOT NULL CHECK(typeof(created_at)='text'),
        PRIMARY KEY(item_id,binding_id)
    );
INSERT INTO "work_item_sessions" VALUES(3,'binding','a');
CREATE TABLE work_items (
        item_id INTEGER PRIMARY KEY AUTOINCREMENT CHECK(item_id > 0),
        app_id TEXT NOT NULL CHECK(typeof(app_id)='text' AND length(app_id)>0),
        revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision>0),
        title TEXT NOT NULL CHECK(typeof(title)='text' AND length(title) BETWEEN 1 AND 120),
        description TEXT NOT NULL CHECK(typeof(description)='text' AND length(description)<=1000),
        status TEXT NOT NULL CHECK(typeof(status)='text' AND status IN ('todo','in_progress','needs_user','done','cancelled')),
        create_request_id TEXT NOT NULL CHECK(typeof(create_request_id)='text' AND length(create_request_id) BETWEEN 1 AND 200),
        create_request_digest TEXT NOT NULL CHECK(typeof(create_request_digest)='text' AND length(create_request_digest)=64),
        created_at TEXT NOT NULL CHECK(typeof(created_at)='text'),
        updated_at TEXT NOT NULL CHECK(typeof(updated_at)='text'),
        UNIQUE(app_id, create_request_id)
    );
INSERT INTO "work_items" VALUES(3,'app',1,'Track work','','todo','r','0000000000000000000000000000000000000000000000000000000000000000','a','b');
CREATE INDEX bindings_by_scope
                    ON bindings(scope_key, activated_at DESC, created_at DESC);
CREATE INDEX bindings_global_created
    ON bindings(created_at DESC, binding_id DESC)
    ;
CREATE INDEX bindings_project_created
    ON bindings(project_alias, created_at DESC, binding_id DESC)
    ;
CREATE INDEX bindings_scope_created
    ON bindings(scope_key, created_at DESC, binding_id DESC)
    ;
CREATE INDEX schedule_plans_due ON schedule_plans(app_id, enabled, next_due_at) WHERE deleted = 0;
CREATE INDEX schedule_plans_project ON schedule_plans(project_alias, deleted);
CREATE UNIQUE INDEX schedule_runs_barrier ON schedule_runs(plan_id) WHERE barrier != 'released';
CREATE UNIQUE INDEX schedule_runs_binding ON schedule_runs(binding_id) WHERE binding_id IS NOT NULL AND target_kind = 'new_topic';
CREATE UNIQUE INDEX schedule_runs_due ON schedule_runs(plan_id, due_at) WHERE trigger_source = 'scheduled';
CREATE INDEX schedule_runs_plan ON schedule_runs(plan_id, due_at DESC, run_id DESC);
CREATE UNIQUE INDEX schedule_runs_root ON schedule_runs(app_id, chat_id, root_message_id) WHERE root_message_id IS NOT NULL AND target_kind = 'new_topic';
CREATE UNIQUE INDEX schedule_runs_topic ON schedule_runs(app_id, chat_id, topic_id) WHERE topic_id IS NOT NULL AND target_kind = 'new_topic';
CREATE INDEX scopes_chat_topic_kind
    ON scopes(chat_id, topic_id, kind, scope_key)
    ;
CREATE INDEX scopes_kind_chat_topic
    ON scopes(kind, chat_id, topic_id, scope_key)
    ;
CREATE UNIQUE INDEX session_defaults_chat ON session_defaults(app_id, chat_id) WHERE kind = 'chat';
CREATE UNIQUE INDEX session_defaults_position ON session_defaults(app_id, position) WHERE kind = 'group_name';
CREATE UNIQUE INDEX side_topics_by_root
                    ON side_topics(app_id, chat_id, root_message_id)
                    WHERE root_message_id IS NOT NULL;
CREATE UNIQUE INDEX side_topics_by_topic
                    ON side_topics(app_id, chat_id, topic_id)
                    WHERE topic_id IS NOT NULL;
CREATE INDEX side_topics_chat_topic_created
    ON side_topics(chat_id, topic_id, created_at DESC, side_id DESC)
    ;
CREATE INDEX side_topics_global_created
    ON side_topics(created_at DESC, side_id DESC)
    ;
CREATE INDEX side_topics_parent_created
    ON side_topics(parent_binding_id, created_at DESC, side_id DESC)
    ;
CREATE INDEX side_topics_state_created
    ON side_topics(state, created_at DESC, side_id DESC)
    ;
CREATE TRIGGER bindings_context_scope_insert
    BEFORE INSERT ON bindings
    WHEN NEW.message_context_mode = 'catch-up'
         AND EXISTS (
             SELECT 1
             FROM scopes
             WHERE scope_key = NEW.scope_key
               AND kind = 'direct'
         )
    BEGIN
        SELECT RAISE(
            ABORT,
            'direct Binding cannot use catch-up context'
        );
    END;
CREATE TRIGGER bindings_context_scope_update
    BEFORE UPDATE OF scope_key, message_context_mode,
        context_anchor_message_id, context_anchor_create_time_ms
    ON bindings
    WHEN NEW.message_context_mode = 'catch-up'
         AND EXISTS (
             SELECT 1
             FROM scopes
             WHERE scope_key = NEW.scope_key
               AND kind = 'direct'
         )
    BEGIN
        SELECT RAISE(
            ABORT,
            'direct Binding cannot use catch-up context'
        );
    END;
CREATE TRIGGER bindings_context_shape_insert
    BEFORE INSERT ON bindings
    WHEN NOT (
        (
            NEW.message_context_mode = 'current-only'
            AND NEW.context_anchor_message_id IS NULL
            AND NEW.context_anchor_create_time_ms IS NULL
        ) OR (
            NEW.message_context_mode = 'catch-up'
            AND NEW.context_anchor_message_id IS NOT NULL
            AND length(NEW.context_anchor_message_id) > 0
            AND NEW.context_anchor_create_time_ms IS NOT NULL
            AND typeof(NEW.context_anchor_create_time_ms) = 'integer'
            AND NEW.context_anchor_create_time_ms > 0
        )
    )
    BEGIN
        SELECT RAISE(
            ABORT,
            'Binding context must match its mode'
        );
    END;
CREATE TRIGGER bindings_context_shape_update
    BEFORE UPDATE OF message_context_mode,
        context_anchor_message_id, context_anchor_create_time_ms
    ON bindings
    WHEN NOT (
        (
            NEW.message_context_mode = 'current-only'
            AND NEW.context_anchor_message_id IS NULL
            AND NEW.context_anchor_create_time_ms IS NULL
        ) OR (
            NEW.message_context_mode = 'catch-up'
            AND NEW.context_anchor_message_id IS NOT NULL
            AND length(NEW.context_anchor_message_id) > 0
            AND NEW.context_anchor_create_time_ms IS NOT NULL
            AND typeof(NEW.context_anchor_create_time_ms) = 'integer'
            AND NEW.context_anchor_create_time_ms > 0
        )
    )
    BEGIN
        SELECT RAISE(
            ABORT,
            'Binding context must match its mode'
        );
    END;
CREATE TRIGGER bindings_turn_settings_insert
                    BEFORE INSERT ON bindings
                    WHEN NOT (
                        (
                            NEW.model_id IS NULL
                            AND NEW.effort_id IS NULL
                            AND NEW.service_tier_id IS NULL
                        ) OR (
                            NEW.model_id IS NOT NULL
                            AND NEW.effort_id IS NOT NULL
                            AND NEW.service_tier_id IS NOT NULL
                            AND length(NEW.model_id) > 0
                            AND length(NEW.effort_id) > 0
                            AND length(NEW.service_tier_id) > 0
                        )
                    )
                    BEGIN
                        SELECT RAISE(
                            ABORT,
                            'Binding Turn settings must be all NULL or all set'
                        );
                    END;
CREATE TRIGGER bindings_turn_settings_update
                    BEFORE UPDATE OF model_id, effort_id, service_tier_id ON bindings
                    WHEN NOT (
                        (
                            NEW.model_id IS NULL
                            AND NEW.effort_id IS NULL
                            AND NEW.service_tier_id IS NULL
                        ) OR (
                            NEW.model_id IS NOT NULL
                            AND NEW.effort_id IS NOT NULL
                            AND NEW.service_tier_id IS NOT NULL
                            AND length(NEW.model_id) > 0
                            AND length(NEW.effort_id) > 0
                            AND length(NEW.service_tier_id) > 0
                        )
                    )
                    BEGIN
                        SELECT RAISE(
                            ABORT,
                            'Binding Turn settings must be all NULL or all set'
                        );
                    END;
CREATE TRIGGER scopes_activate_binding
                    AFTER UPDATE OF active_binding_id ON scopes
                    WHEN NEW.active_binding_id IS NOT NULL
                    BEGIN
                        UPDATE bindings
                        SET ever_activated = 1
                        WHERE binding_id = NEW.active_binding_id
                          AND scope_key = NEW.scope_key;
                    END;
CREATE TRIGGER scopes_context_kind_update
    BEFORE UPDATE OF kind ON scopes
    WHEN NEW.kind = 'direct'
         AND EXISTS (
             SELECT 1
             FROM bindings
             WHERE scope_key = NEW.scope_key
               AND message_context_mode = 'catch-up'
         )
    BEGIN
        SELECT RAISE(
            ABORT,
            'direct Scope cannot contain catch-up Binding'
        );
    END;
CREATE INDEX worktrees_project ON managed_worktrees(project_alias, project_generation, created_at, worktree_id);
CREATE INDEX worktrees_created ON managed_worktrees(created_at, worktree_id);
CREATE INDEX bindings_worktree ON bindings(worktree_id);
CREATE INDEX dedup_keys_expiry ON dedup_keys(expires_at);
CREATE INDEX schedule_requests_expiry ON schedule_requests(expires_at);
CREATE INDEX schedule_runs_binding_target ON schedule_runs(binding_id) WHERE target_kind = 'binding';
CREATE INDEX schedule_plans_binding_target ON schedule_plans(target_binding_id) WHERE target_kind = 'binding' AND deleted = 0;
CREATE INDEX schedule_runs_project_pending ON schedule_runs(project_alias, run_id) WHERE barrier != 'released' OR error_code = 'publishing_unknown';
CREATE INDEX work_items_updated ON work_items(app_id,updated_at DESC,item_id DESC);
CREATE INDEX work_items_status_updated ON work_items(app_id,status,updated_at DESC,item_id DESC);
CREATE INDEX work_item_binding ON work_item_sessions(binding_id,item_id);
CREATE INDEX work_item_target ON work_item_relations(target_item_id,type,source_item_id);
CREATE INDEX work_item_label_key ON work_item_labels(label_key,item_id);
DELETE FROM "sqlite_sequence";
INSERT INTO "sqlite_sequence" VALUES('work_items',3);
CREATE INDEX bindings_working_cwd ON bindings(working_cwd, binding_id);
COMMIT;
