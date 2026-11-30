"""Per-user Supabase access; never share mutable authentication between users."""
import os


def _secret_key_header(request):
    key = request.headers.get('apikey', '')
    if key.startswith('sb_secret_') and request.headers.get('authorization') == f'Bearer {key}':
        request.headers.pop('authorization')


class ProjectDatabase:
    def __init__(self, access_token, *, allow_anonymous=False, storage_root=None):
        from supabase import create_client
        url, key = os.getenv('SUPABASE_URL'), os.getenv('SUPABASE_KEY')
        if not url or not key or (not access_token and not allow_anonymous):
            raise ValueError('数据库或登录信息未配置')
        self.client = create_client(url, key)
        self.storage_root = storage_root
        if access_token:
            self.client.postgrest.auth(access_token)

    @classmethod
    def for_server(cls):
        """Create a separate privileged client for internal reads and account administration."""
        from supabase import create_client
        url, key = os.getenv('SUPABASE_URL'), os.getenv('LOCATOOL_SUPABASE_ADMIN_KEY')
        if not url or not key:
            raise RuntimeError('工作台权限服务尚未配置')
        database = cls.__new__(cls)
        if key.startswith('sb_secret_'):
            from httpx import Client
            from supabase.lib.client_options import SyncClientOptions
            # The SDK also copies API keys into Bearer. Opaque keys belong on apikey.
            transport = Client(event_hooks={'request': [_secret_key_header]})
            database.client = create_client(url, key, options=SyncClientOptions(httpx_client=transport))
        else:
            database.client = create_client(url, key)
        database.storage_root = None
        return database

    def get_game_profile(self, project_id):
        response = (self.client.table('game_profiles').select('tone_style')
                    .eq('game_id', project_id.lower().strip()).limit(1).execute())
        return response.data[0]['tone_style'] if response.data else ''

    def upsert_game_profile(self, project_id, profile):
        from .resources import invalidate_resources
        try:
            self.client.table('game_profiles').upsert(
                {'game_id': project_id.lower().strip(), 'tone_style': profile.strip()},
                on_conflict='game_id').execute()
        finally:
            invalidate_resources(project_id, storage_root=self.storage_root)
