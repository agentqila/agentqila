"""Department ownership and assisted onboarding within existing account authority."""
from starlette.requests import Request
from starlette.concurrency import run_in_threadpool
from context_compiler import catalog, department_store as store, workspace_api
from context_compiler.catalog_api import _bad, _json_body


def register_routes(app, get_db, audit=None):
    h = workspace_api.register_routes(app, get_db, audit, helpers_only=True)

    def unavailable():
        return None if h.features() else _bad(404, 'department_shared_mode_required')

    async def create_and_audit(request, operation, action, resource_key):
        out, replicas, error = await run_in_threadpool(h.write, operation)
        if error:
            return error
        await h.record(request, action, out[resource_key], '', replicas)
        return {**out, **({'replicas': replicas} if replicas else {})}

    @app.get('/api/account/departments')
    def departments():
        if unavailable():
            return unavailable()
        out, error = h.read(lambda c: store.listing(c, catalog.ORG_DEFAULT))
        return error or {'departments': out}

    @app.post('/api/account/departments')
    async def create(request: Request):
        if unavailable():
            return unavailable()
        body, error = await _json_body(request)
        if error:
            return error
        return await create_and_audit(request, lambda c, actor: store.create(c, catalog.ORG_DEFAULT, body, actor),
                                      'department_create', 'id')

    @app.patch('/api/account/departments/{department_id}')
    async def update(department_id: str, request: Request):
        if unavailable():
            return unavailable()
        body, error = await _json_body(request)
        if error:
            return error
        return await h.do_write(request, lambda c, actor: store.update(c, catalog.ORG_DEFAULT, department_id, body, actor),
                                'department_update', department_id, missing='department_not_found', answer=lambda out: out)

    @app.put('/api/account/workspaces/{workspace_id}/department')
    async def assign(workspace_id: str, request: Request):
        if unavailable():
            return unavailable()
        body, error = await _json_body(request)
        if error:
            return error
        if not {'department_id', 'expected_version'} <= set(body) or set(body) - {'department_id', 'expected_version', 'expected_policy_version'} or type(body['expected_version']) is not int:
            return _bad(400, 'expected_version_required')
        return await h.do_write(request, lambda c, actor: store.assign(c, catalog.ORG_DEFAULT, workspace_id,
            body['department_id'], actor, expected_version=body['expected_version'], expected_policy_version=body.get('expected_policy_version')),
            'workspace_department_assign', workspace_id, answer=lambda out: out)

    @app.get('/api/account/departments/{department_id}/policy')
    def policy(department_id: str):
        if unavailable():
            return unavailable()
        out, error = h.read(lambda c: store.policy(c, catalog.ORG_DEFAULT, department_id))
        if error or out is None:
            return error or _bad(404, 'department_not_found')
        from context_compiler.evaluation_catalog import metric_catalog
        return {**out, 'metric_catalog': metric_catalog()}

    @app.put('/api/account/departments/{department_id}/policy')
    async def save_policy(department_id: str, request: Request):
        if unavailable():
            return unavailable()
        body, error = await _json_body(request)
        if error:
            return error
        return await h.do_write(request, lambda c, actor: store.set_policy(c, catalog.ORG_DEFAULT, department_id, body, actor),
                                'department_policy_update', department_id, missing='department_not_found', answer=lambda out: out)

    @app.get('/api/account/workspaces/{workspace_id}/department-preview/{department_id}')
    def preview(workspace_id: str, department_id: str):
        if unavailable():
            return unavailable()
        def read(c):
            from context_compiler import application_store as apps
            current = store.mapping(c, workspace_id)
            target = store.policy(c, catalog.ORG_DEFAULT, department_id)
            if current is None or current['org_id'] != catalog.ORG_DEFAULT or target is None:
                return None
            applications = []
            for application in apps.list_applications(c, workspace_id):
                for agent in [None, *application['agents']]:
                    before = apps.effective_configuration(c, workspace_id, application, agent)
                    after = apps.effective_configuration(c, workspace_id, application, agent, department_policy=target)
                    applications.append({'application_id': application['application_id'], 'name': application['name'],
                        'agent_id': agent, 'before': before['effective_config'], 'after': after['effective_config']})
            return {'mapping': current, 'target': target, 'applications': applications}
        out, error = h.read(read)
        return error or out or _bad(404, 'workspace_or_department_not_found')

    @app.post('/api/account/onboarding/workspace')
    async def bootstrap(request: Request):
        if unavailable():
            return unavailable()
        body, error = await _json_body(request)
        if error:
            return error
        return await create_and_audit(request, lambda c, actor: store.bootstrap_workspace(c, catalog.ORG_DEFAULT, body, actor),
                                      'onboarding_workspace_create', 'workspace_id')

    @app.post('/api/account/workspaces/{workspace_id}/applications/{application_id}/runs-access')
    async def grant_runs_access(workspace_id: str, application_id: str, request: Request):
        if unavailable():
            return unavailable()
        def grant(c, actor):
            from context_compiler import application_store, workspace_store, catalog_store
            application = application_store.get(c, workspace_id, application_id)
            own = c.execute('SELECT org_id FROM cc_workspaces WHERE workspace_id=%s', (workspace_id,)).fetchone()
            if application is None or own is None or own[0] != catalog.ORG_DEFAULT:
                return None
            workspace = workspace_store.workspace_summary(c, workspace_id)
            namespace = workspace.get('runs_schema_id')
            if not namespace:
                raise workspace_store.WorkspaceWriteError('runs_namespace_required')
            if application['status'] != 'active':
                raise workspace_store.WorkspaceWriteError('application_disabled')
            catalog_store.set_grant(c, application['principal_id'], namespace, 'read', actor)
            return {'application_id': application_id, 'namespace_id': namespace, 'privilege': 'read'}
        return await h.do_write(request, grant, 'application_runs_read_grant', application_id,
                                missing='application_not_found', answer=lambda out: out)

    @app.get('/api/w/{workspace_id}/department')
    def workspace_department(workspace_id: str):
        if unavailable():
            return unavailable()
        out, error = h.read(lambda c: store.mapping(c, workspace_id))
        return error or out or _bad(404, 'department_not_found')
