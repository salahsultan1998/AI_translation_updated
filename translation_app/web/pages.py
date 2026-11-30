from flask import Blueprint, abort, render_template, redirect, url_for
from translation_app.services.projects import get_project, list_languages, list_projects
from translation_app.services.settings import DEFAULT_BATCH_SIZE, model_settings
from translation_app.web.access import require_project, workspace_access

pages = Blueprint('pages', __name__)


def project_view(project):
    names = {item['id']: item['name'] for item in list_languages(project['id'])}
    result = dict(project)
    result['languages'] = [{'id': language, 'name': names[language]} for language in project['languages']]
    return result


@pages.get('/')
def home():
    return redirect(url_for('pages.projects'))


@pages.get('/projects')
def projects():
    access = workspace_access()
    visible = [project for project in list_projects() if not access or access.can_enter(project)]
    return render_template('projects.html', projects=visible, is_admin=bool(access and access.is_admin))


def workspace_for(project_id):
    try:
        project = project_view(get_project(project_id))
    except ValueError:
        abort(404)
    if not project.get('enabled', True):
        abort(404)
    grant = require_project(project)
    models, default = model_settings()
    return render_template('workspace.html', project=project, model_options=models, default_model=default,
                           default_batch_size=DEFAULT_BATCH_SIZE, access_managed=grant is not None,
                           can_read_terms=grant is None or grant['terms_access'] != 'none',
                           can_read_memory=grant is None or grant['memory_access'] != 'none',
                           can_edit_prompts=grant is None or grant['can_edit_prompts'])


@pages.get('/direct')
def direct():
    return workspace_for('direct')


@pages.get('/projects/<project_id>')
def workspace(project_id):
    if project_id == 'direct':
        return redirect(url_for('pages.direct'))
    return workspace_for(project_id)
