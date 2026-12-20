"""Application onboarding. Path workspace authorization is enforced by ScopeGuard."""
from starlette.requests import Request
from starlette.concurrency import run_in_threadpool

from context_compiler import application_store as store, idp_store, workspace_api, workload_store, workspace_mode
from context_compiler.catalog_api import _bad, _json_body


def _embedded_permitted(c, workspace_id):
    from context_compiler import runtime_store
    return (runtime_store.get_runtime(c, workspace_id) or {}).get('placement') == 'proxy_or_embedded'


def _checks(c, workspace_id, application, access_allowed):
    """Each check from stored evidence only. `observed` means a record exists; `not_observed` means none yet."""
    aid = application['application_id']
    beats = c.execute('SELECT COUNT(*), COALESCE(SUM((health->>%s)::bigint),0), COALESCE(SUM((health->>%s)::bigint),0) '
                      'FROM cc_agent_instances WHERE application_id=%s',
                      ('records_dropped', 'upload_errors', aid)).fetchone()
    tools = c.execute("SELECT COUNT(*) FROM cc_exec_events e JOIN cc_run_applications r ON r.run_id=e.run_id "
                      "WHERE r.application_id=%s AND e.workspace_id=%s AND e.type='tool'", (aid, workspace_id)).fetchone()[0]
    evals = c.execute("SELECT COUNT(*) FROM cc_eval_runs v JOIN cc_run_applications r ON "
                      "r.run_id::text=v.target_config->'recorded_evaluation'->>'source_run_id' "
                      "WHERE r.application_id=%s AND v.workspace_id=%s", (aid, workspace_id)).fetchone()[0]
    mode = application.get('integration_mode') or 'both'
    seen = lambda n: 'observed' if n else 'not_observed'
    checks = {'registration': 'configured',
              'resource_access': 'configured' if access_allowed else 'not_configured',
              'execution_capture': seen(application['recent_runs']),
              'tool_capture': seen(tools), 'evaluation': seen(evals)}
    if mode != 'proxy':
        checks['embedded_placement'] = 'permitted' if _embedded_permitted(c, workspace_id) else 'not_permitted'
        # a heartbeat is only accepted from an authenticated runtime of this application
        checks['authentication'] = seen(beats[0])
        checks['telemetry_health'] = ('not_observed' if not beats[0] else
                                      'records_dropped' if beats[1] or beats[2] else 'healthy')
    else:
        checks['authentication'] = seen(application['recent_runs'])
    return checks


def register_routes(app, get_db, audit=None):
    h = workspace_api.register_routes(app, get_db, audit, helpers_only=True)

    @app.get('/api/w/{workspace_id}/applications/{application_id}/setup')
    def application_setup(workspace_id: str, application_id: str, request: Request):
        if refuse(workspace_id):
            return refuse(workspace_id)
        import os
        from context_compiler import onboarding_setup
        server = (os.environ.get('CC_DASHBOARD_PUBLIC_URL') or str(request.base_url)).rstrip('/')
        def read(c):
            application = store.get(c, workspace_id, application_id)
            if application is None:
                return None
            out = onboarding_setup.setup(application, workspace_id, server,
                                         embedded_permitted=_embedded_permitted(c, workspace_id))
            if 'proxy' in out:
                out['proxy']['proxy_url'] = os.environ.get('CC_PROXY_URL', '').strip().rstrip('/') or None
            return out
        out, err = h.read(read)
        return err or out or _bad(404, 'application_not_found')

    def refuse(workspace):
        # shared always; a local install when the workspace hierarchy is on (CC_LOCAL_WORKSPACES not off)
        return h.bad_ws(workspace) or (None if workspace_mode.workspace_features(app) else _bad(404, 'applications_need_shared_mode'))

    @app.get('/api/w/{workspace_id}/agent-status')
    def agent_status(workspace_id: str):
        if refuse(workspace_id):
            return refuse(workspace_id)
        from context_compiler import agent_presence
        out, error = h.read(lambda c: agent_presence.listing(c, workspace_id))
        return error or out

    @app.get('/api/w/{workspace_id}/application-defaults')
    def workspace_defaults(workspace_id: str):
        if refuse(workspace_id):
            return refuse(workspace_id)
        out, err = h.read(lambda c: store.defaults(c, workspace_id))
        return err or out

    @app.put('/api/w/{workspace_id}/application-defaults')
    async def save_defaults(workspace_id: str, request: Request):
        if refuse(workspace_id):
            return refuse(workspace_id)
        body, err = await _json_body(request)
        if err:
            return err
        return await h.do_write(request, lambda c, who: store.set_defaults(c, workspace_id, body),
                                'application_defaults_update', workspace_id, answer=lambda out: out)

    @app.get('/api/w/{workspace_id}/applications')
    def listing(workspace_id: str):
        if refuse(workspace_id):
            return refuse(workspace_id)
        def rows(c):
            used = store.usage(c, workspace_id)
            return [{**a, 'usage': used.get(a['application_id'], {'runs': 0, 'last_used': None, 'cost_usd': 0.0, 'requests': 0})}
                    for a in store.list_applications(c, workspace_id)]
        out, err = h.read(rows)
        from context_compiler.evaluation_catalog import metric_catalog
        from context_compiler import client_profiles
        from context_compiler import metric_defs
        return err or {'applications': out, 'metric_catalog': metric_catalog(),
                       'usage_definitions': {'runs': metric_defs.definition('runs'), 'requests': metric_defs.definition('requests'),
                                             'cost_usd': metric_defs.definition('spend')},
                       'client_profiles': sorted(client_profiles.effective().get('clients', {})),
                       'client_profile_labels': client_profiles.builtin_labels()}

    @app.get('/api/w/{workspace_id}/applications/{application_id}')
    def detail(workspace_id: str, application_id: str):
        if refuse(workspace_id):
            return refuse(workspace_id)
        def read(c):
            application = store.get(c, workspace_id, application_id)
            if application:
                application['recent_runs'] = store.recent_runs(c, workspace_id, application_id)
                application['workspace_defaults'] = store.defaults(c, workspace_id)
                application.update(store.effective_configuration(c, workspace_id, application))
                from context_compiler import catalog, workspace_store, runtime_api
                workspace = workspace_store.workspace_summary(c, workspace_id)
                namespace = (workspace or {}).get('runs_schema_id')
                access = catalog.ws_decide(h.cache().get(c), runtime_api._principal2(c, application['principal_id']),
                                          workspace_id, namespace, 'read') if namespace else {'allowed': False}
                application['setup_checks'] = _checks(c, workspace_id, application, access.get('allowed'))
            return application
        out, err = h.read(read)
        return err or out or _bad(404, 'application_not_found')

    @app.post('/api/w/{workspace_id}/applications', status_code=201)
    async def create(workspace_id: str, request: Request):
        if refuse(workspace_id):
            return refuse(workspace_id)
        body, err = await _json_body(request)
        if err:
            return err
        # A registered application's explicit profile must exist, never silently use the default. An embedded-only
        # application that names none gets the built-in embedded SDK profile (not one of the coding-agent profiles).
        from context_compiler import client_profiles
        if isinstance(body, dict) and 'client_profile' not in body and body.get('integration_mode') == 'embedded':
            body['client_profile'] = client_profiles.EMBEDDED_SDK
        profiles = client_profiles.effective().get('clients', [])
        ids = set(profiles) if isinstance(profiles, dict) else {p.get('id') for p in profiles if isinstance(p, dict)}
        if body.get('client_profile') not in ids:
            return _bad(400, 'unknown_client_profile')
        return await h.do_write(request, lambda c, who: store.create(c, workspace_id, body, who),
                                'application_create', workspace_id, answer=lambda out: out)

    @app.patch('/api/w/{workspace_id}/applications/{application_id}')
    async def update(workspace_id: str, application_id: str, request: Request):
        if refuse(workspace_id):
            return refuse(workspace_id)
        body, err = await _json_body(request)
        if err:
            return err
        return await h.do_write(request, lambda c, who: store.update(c, workspace_id, application_id, body, who),
                                'application_update', application_id, missing='application_not_found', answer=lambda out: out)

    @app.post('/api/w/{workspace_id}/applications/{application_id}/credentials')
    async def credential(workspace_id: str, application_id: str, request: Request):
        if refuse(workspace_id):
            return refuse(workspace_id)
        def issue(c, who):
            application = store.get(c, workspace_id, application_id)
            if application is None:
                return None
            if application['status'] != 'active':
                store.invalid('application_disabled')
            return idp_store.issue_client_credential(c, application['principal_id'], who)
        out, replicas, err = await run_in_threadpool(h.write, issue)
        if err:
            return err
        if out is None:
            return _bad(404, 'application_not_found')
        await h.record(request, 'application_credential_issue', application_id, '', replicas)
        from starlette.responses import JSONResponse
        return JSONResponse(out, headers={'Cache-Control': 'no-store'})

    @app.post('/api/w/{workspace_id}/applications/{application_id}/proxy-token')
    async def proxy_token(workspace_id: str, application_id: str, request: Request):
        """A workspace token (`ccwt_`) of the application's own principal, for a proxied client (Claude Code, Codex, an SDK
        pointed at the proxy): its runs are attributed to this application, as an embedded credential's are (hybrid)."""
        if refuse(workspace_id):
            return refuse(workspace_id)
        body, err = await _json_body(request)
        if err:
            return err
        days = body.get('expires_days') if isinstance(body, dict) else None
        if days is not None and (isinstance(days, bool) or not isinstance(days, int)):
            return _bad(400, "expires_days must be between 1 and the organization's maximum")

        def mint(c, who):
            import time
            from context_compiler import catalog, workspace_store as ws_store
            application = store.get(c, workspace_id, application_id)
            if application is None:
                return None
            if application['status'] != 'active':
                store.invalid('application_disabled')
            if (application.get('integration_mode') or 'both') == 'embedded':
                store.invalid('application_not_proxied')
            minted = ws_store.create_token(c, workspace_id, application['principal_id'], f"proxy:{application['name']}"[:120],
                                           days, ws_store.get_settings(c), actor=who)
            facts = ws_store.token_facts(c, minted['token_id'])
            check = catalog.token_check(minted['token'], facts and facts['facts'], int(time.time()))
            if not check.get('allowed'):
                store.invalid('application_token_refused')
            return minted
        out, replicas, err = await run_in_threadpool(h.write, mint)
        if err:
            return err
        if out is None:
            return _bad(404, 'application_not_found')
        await h.record(request, 'application_proxy_token_issue', application_id, f"prefix={out['prefix']}", replicas)
        from starlette.responses import JSONResponse
        return JSONResponse({'token': out['token'], 'token_id': out['token_id'], 'prefix': out['prefix'],
                             'expires_at': out['expires_at']}, headers={'Cache-Control': 'no-store'})

    # -- the application use list (use_list_store; Rust decides). Workspace admins / org admins only (scope.py). --
    @app.get('/api/w/{workspace_id}/applications/{application_id}/use-list')
    def use_list(workspace_id: str, application_id: str, request: Request):
        if refuse(workspace_id):
            return refuse(workspace_id)
        from context_compiler import use_list_store
        out, err = h.read(lambda c: use_list_store.view(c, workspace_id, application_id, request.query_params.get('days', 7)))
        return err or out or _bad(404, 'application_not_found')

    @app.put('/api/w/{workspace_id}/applications/{application_id}/use-list')
    async def use_list_update(workspace_id: str, application_id: str, request: Request):
        if refuse(workspace_id):
            return refuse(workspace_id)
        body, err = await _json_body(request)
        if err:
            return err
        from context_compiler import use_list_store
        detail = (f"mode={body.get('mode', '-')}; add={len(body.get('add') or [])}; remove={len(body.get('remove') or [])}"
                  if isinstance(body, dict) else '')
        return await h.do_write(request, lambda c, who: use_list_store.update(c, workspace_id, application_id, body, who),
                                'application_use_list_update', application_id, detail,
                                missing='application_not_found', answer=lambda out: out)

    @app.get('/api/w/{workspace_id}/applications/{application_id}/use-list/observed')
    def use_list_observed(workspace_id: str, application_id: str, request: Request):
        if refuse(workspace_id):
            return refuse(workspace_id)
        from context_compiler import use_list_store
        out, err = h.read(lambda c: use_list_store.observed(c, workspace_id, application_id,
                                                            request.query_params.get('days', 7)))
        return err or out or _bad(404, 'application_not_found')

    @app.put('/api/w/{workspace_id}/applications/{application_id}/agents/{agent_id}/use-list')
    async def agent_use_list(workspace_id: str, application_id: str, agent_id: str, request: Request):
        if refuse(workspace_id):
            return refuse(workspace_id)
        body, err = await _json_body(request)
        if err:
            return err
        from context_compiler import use_list_store
        return await h.do_write(request, lambda c, who: use_list_store.narrow(c, workspace_id, application_id, agent_id, body, who),
                                'application_agent_use_list_update', application_id, f'agent={agent_id[:64]}',
                                missing='application_not_found', answer=lambda out: out)

    @app.get('/api/w/{workspace_id}/resource-use')
    def resource_use(workspace_id: str):
        """`{asset_id: applications with an explicit use grant}` for the Tools / MCP gateway 'used by N' links."""
        if refuse(workspace_id):
            return refuse(workspace_id)
        from context_compiler import use_list_store
        out, err = h.read(lambda c: use_list_store.usage(c, workspace_id))
        return err or {'used_by': out}

    @app.post('/api/w/{workspace_id}/applications/{application_id}/federation')
    async def federation(workspace_id: str, application_id: str, request: Request):
        if refuse(workspace_id):
            return refuse(workspace_id)
        body, err = await _json_body(request)
        if err:
            return err
        if set(body) - {'provider', 'match', 'session_match', 'issuer', 'audience'}:
            return _bad(400, 'invalid_federation_field')
        def bind(c, who):
            application = store.get(c, workspace_id, application_id)
            if application is None:
                return None
            if application['status'] != 'active':
                store.invalid('application_disabled')
            return workload_store.create(c, {**body, 'principal_id': application['principal_id'], 'workspace_id': workspace_id}, who)
        return await h.do_write(request, bind, 'application_federation_create', application_id,
                                missing='application_not_found', answer=lambda out: out)

    # -- discovery: what an instrumented process was seen running (application_discovery; admins approve) --
    @app.get('/api/w/{workspace_id}/application-proposals')
    def proposals(workspace_id: str):
        if refuse(workspace_id):
            return refuse(workspace_id)
        from context_compiler import application_discovery as discovery
        out, err = h.read(lambda c: discovery.proposals(c, workspace_id))
        return err or {'proposals': out}

    @app.post('/api/w/{workspace_id}/application-proposals/{name}/approve', status_code=201)
    async def proposal_approve(workspace_id: str, name: str, request: Request):
        if refuse(workspace_id):
            return refuse(workspace_id)
        from context_compiler import application_discovery as discovery
        return await h.do_write(request, lambda c, who: discovery.approve(c, workspace_id, name, who),
                                'application_proposal_approve', name, missing='proposal_not_found', answer=lambda out: out)

    @app.post('/api/w/{workspace_id}/application-proposals/{name}/dismiss')
    async def proposal_dismiss(workspace_id: str, name: str, request: Request):
        if refuse(workspace_id):
            return refuse(workspace_id)
        from context_compiler import application_discovery as discovery
        return await h.do_write(request, lambda c, who: discovery.dismiss(c, workspace_id, name),
                                'application_proposal_dismiss', name, missing='proposal_not_found', answer=lambda out: out)

    # -- agent discovery: agent ids a process reported that its application does not list (agent_discovery; admins approve) --
    @app.get('/api/w/{workspace_id}/agent-proposals')
    def agent_proposals(workspace_id: str):
        if refuse(workspace_id):
            return refuse(workspace_id)
        from context_compiler import agent_discovery as agents
        out, err = h.read(lambda c: agents.proposals(c, workspace_id))
        return err or out

    @app.put('/api/w/{workspace_id}/agent-proposals/settings')
    async def agent_proposal_settings(workspace_id: str, request: Request):
        if refuse(workspace_id):
            return refuse(workspace_id)
        body, err = await _json_body(request)
        if err:
            return err
        from context_compiler import agent_discovery as agents
        if not isinstance(body, dict) or set(body) != {'auto_register'}:
            return _bad(400, 'invalid_agent_setting')
        return await h.do_write(request, lambda c, who: agents.set_auto_register(c, workspace_id, body['auto_register'], who),
                                'agent_auto_register', workspace_id, answer=lambda out: out)

    @app.post('/api/w/{workspace_id}/agent-proposals/{application_id}/{agent}/approve', status_code=201)
    async def agent_proposal_approve(workspace_id: str, application_id: str, agent: str, request: Request):
        if refuse(workspace_id):
            return refuse(workspace_id)
        from context_compiler import agent_discovery as agents
        return await h.do_write(request, lambda c, who: agents.approve(c, workspace_id, application_id, agent, who),
                                'agent_proposal_approve', agent, missing='proposal_not_found', answer=lambda out: out)

    @app.post('/api/w/{workspace_id}/agent-proposals/{application_id}/{agent}/dismiss')
    async def agent_proposal_dismiss(workspace_id: str, application_id: str, agent: str, request: Request):
        if refuse(workspace_id):
            return refuse(workspace_id)
        from context_compiler import agent_discovery as agents
        return await h.do_write(request, lambda c, who: agents.dismiss(c, workspace_id, application_id, agent),
                                'agent_proposal_dismiss', agent, missing='proposal_not_found', answer=lambda out: out)

    @app.get('/api/w/{workspace_id}/applications/{application_id}/runs')
    def application_runs(workspace_id: str, application_id: str, limit: int = 100):
        if refuse(workspace_id):
            return refuse(workspace_id)
        out, err = h.read(lambda c: store.runs(c, workspace_id, application_id, limit))
        return err or ({'runs': out} if out is not None else _bad(404, 'application_not_found'))

    @app.get('/api/w/{workspace_id}/applications/{application_id}/agents')
    def application_agents(workspace_id: str, application_id: str):
        if refuse(workspace_id):
            return refuse(workspace_id)
        from context_compiler import application_discovery as discovery
        out, err = h.read(lambda c: discovery.agents(c, workspace_id, application_id))
        return err or out or _bad(404, 'application_not_found')

    @app.post('/api/w/{workspace_id}/applications/{application_id}/agents/{agent_id}/register')
    async def agent_register(workspace_id: str, application_id: str, agent_id: str, request: Request):
        if refuse(workspace_id):
            return refuse(workspace_id)
        from context_compiler import application_discovery as discovery
        return await h.do_write(request, lambda c, who: discovery.register_agent(c, workspace_id, application_id, agent_id, who),
                                'application_agent_register', application_id, f'agent={agent_id[:64]}',
                                missing='application_not_found', answer=lambda out: out)


    # -- the workspace agent registry (agent_registry; Rust decides): one identity per workspace and name,
    #    linked many-to-many to applications, usage split per application from the run facts --
    @app.get('/api/w/{workspace_id}/agent-registry')
    def registry_listing(workspace_id: str):
        if refuse(workspace_id):
            return refuse(workspace_id)
        from context_compiler import agent_registry
        out, err = h.read(lambda c: agent_registry.listing(c, workspace_id))
        return err or {'agents': out, 'owners': agent_registry.unowned_summary(out)}

    @app.get('/api/w/{workspace_id}/agent-registry/{name}')
    def registry_detail(workspace_id: str, name: str):
        if refuse(workspace_id):
            return refuse(workspace_id)
        from context_compiler import agent_registry
        out, err = h.read(lambda c: agent_registry.get(c, workspace_id, name))
        return err or out or _bad(404, 'agent_not_found')

    # -- the Overview's "Pipeline across runs" graph for one agent: the steps of the runs the agent took part in inside this
    #    workspace (cc_run_agents), in a range; the run set is decided by the Rust core (dashboard/pipeline_scope.py) --
    def _agent_pipeline(workspace_id, name, application, rng, fn):
        from context_compiler.dashboard import pipeline_scope as ps
        if rng not in ps.RANGES:
            return _bad(400, 'range must be one of ' + ', '.join(ps.RANGES))
        ids, err = h.read(lambda c: ps.agent_run_ids(c, workspace_id, name, application or None))
        if err:
            return err
        try:
            return fn(ps, get_db(), ids)
        except Exception as e:  # noqa: BLE001 - a fixed message, never the driver's text
            import logging
            logging.getLogger('context_compiler.pipeline_scope').warning('agent pipeline read failed: %s', type(e).__name__)
            return _bad(503, 'agent pipeline read failed')

    @app.get('/api/w/{workspace_id}/agent-registry/{name}/pipeline-graph')
    def registry_pipeline_graph(workspace_id: str, name: str, range: str = 'all', application: str = ''):
        if refuse(workspace_id):
            return refuse(workspace_id)
        return _agent_pipeline(workspace_id, name, application, range, lambda ps, db, ids: ps.graph_doc(db, 'agent', ids, range))

    @app.get('/api/w/{workspace_id}/agent-registry/{name}/pipeline-fired')
    def registry_pipeline_fired(workspace_id: str, name: str, component: str, action: str = '', range: str = 'all',
                                application: str = ''):
        if refuse(workspace_id):
            return refuse(workspace_id)
        from context_compiler import trace
        if component not in trace.COMPONENT_IDS:
            return _bad(400, 'unknown component')
        if action and action not in trace.ACTIONS:
            return _bad(400, 'unknown action')
        actions = [action] if action else list(trace.FIRED_ACTIONS)
        return _agent_pipeline(workspace_id, name, application, range,
                               lambda ps, db, ids: ps.fired_doc(db, ids, component, actions, range))

    @app.put('/api/w/{workspace_id}/agent-registry/{name}')
    async def registry_upsert(workspace_id: str, name: str, request: Request):
        if refuse(workspace_id):
            return refuse(workspace_id)
        body, err = await _json_body(request)
        if err:
            return err
        from context_compiler import agent_registry
        return await h.do_write(request, lambda c, who: agent_registry.upsert(c, workspace_id, name, body, who),
                                'agent_registry_update', name[:64], answer=lambda out: out)

    @app.put('/api/w/{workspace_id}/agent-registry/{name}/applications/{application_id}')
    async def registry_link(workspace_id: str, name: str, application_id: str, request: Request):
        if refuse(workspace_id):
            return refuse(workspace_id)
        from context_compiler import agent_registry
        return await h.do_write(request, lambda c, who: agent_registry.link(c, workspace_id, name, application_id, who),
                                'agent_registry_link', name[:64], f'application={application_id[:64]}',
                                missing='application_not_found', answer=lambda out: out)

    @app.delete('/api/w/{workspace_id}/agent-registry/{name}/applications/{application_id}')
    async def registry_unlink(workspace_id: str, name: str, application_id: str, request: Request):
        if refuse(workspace_id):
            return refuse(workspace_id)
        from context_compiler import agent_registry
        return await h.do_write(request, lambda c, who: agent_registry.unlink(c, workspace_id, name, application_id, who),
                                'agent_registry_unlink', name[:64], f'application={application_id[:64]}',
                                missing='agent_or_application_not_found', answer=lambda out: out)
