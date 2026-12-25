"""Hierarchy, settings and compatibility with the existing meeting roster."""
import os
import sqlite3

KINDS = {
    'federation': '連合', 'association': '組合', 'organization': '組織',
    'suborganization': 'サブ組織', 'term': '期',
}
ORG_TYPES = {
    'board': '理事会', 'standing': '常設委員会', 'voluntary': '任意団体',
    'advisory': '諮問委員会', 'other': 'その他',
}
PARENTS = {
    'federation': (), 'association': ('federation',),
    'organization': ('association',), 'suborganization': ('organization',),
    'term': ('organization', 'suborganization'),
}


def migrate(c):
    c.execute("""CREATE TABLE IF NOT EXISTS groups (
        id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES groups(id),
        kind TEXT NOT NULL, name TEXT NOT NULL, org_type TEXT,
        UNIQUE(parent_id,kind,name))""")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS group_roots ON groups(name) WHERE parent_id IS NULL")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS single_board ON groups(parent_id) WHERE org_type='board'")
    c.execute("CREATE TABLE IF NOT EXISTS meeting_types (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE)")
    c.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    for table, column, definition in (
        ('meetings', 'group_id', 'INTEGER REFERENCES groups(id)'),
        ('meetings', 'type_id', 'INTEGER REFERENCES meeting_types(id)'),
        ('committees', 'group_id', 'INTEGER REFERENCES groups(id)'),
        ('documents', 'association_id', 'INTEGER REFERENCES groups(id)'),
        ('documents', 'meeting_id', 'INTEGER REFERENCES meetings(id)'),
        ('users', 'read_only', 'INTEGER NOT NULL DEFAULT 0'),
    ):
        if column not in {row['name'] for row in c.execute(f'PRAGMA table_info({table})')}:
            c.execute(f'ALTER TABLE {table} ADD COLUMN {column} {definition}')
    if not c.execute("SELECT 1 FROM settings WHERE key='default_association'").fetchone():
        federation = ensure_group(c, None, 'federation', '未所属')
        association = ensure_group(c, federation, 'association', os.getenv('HOA_ORGANIZATION', 'HOA-minutes'))
        values = {'default_association': association, 'currency': 'JPY', 'language': 'ja', 'yen_per_usd': '150'}
        c.executemany('INSERT INTO settings VALUES (?,?)', values.items())
        c.executemany('INSERT INTO meeting_types(name) VALUES (?)', [(name,) for name in ('定例', '臨時', '総会', '説明会', 'その他')])
        c.execute('UPDATE documents SET association_id=? WHERE association_id IS NULL', (association,))
    association = int(settings(c)['default_association'])
    for committee in c.execute('SELECT * FROM committees WHERE group_id IS NULL').fetchall():
        org_type = 'board' if committee['name'] == '理事会' else 'standing'
        group = ensure_group(c, association, 'organization', committee['name'], org_type)
        c.execute('UPDATE committees SET group_id=? WHERE id=?', (group, committee['id']))


def settings(c):
    return dict(c.execute('SELECT key,value FROM settings').fetchall())


def ensure_group(c, parent, kind, name, org_type=None):
    row = c.execute('SELECT id FROM groups WHERE parent_id IS ? AND kind=? AND name=?',
                    (parent, kind, name)).fetchone()
    if row:
        return row['id']
    return write_group(c, None, parent, kind, name, org_type)


def write_group(c, gid, parent, kind, name, org_type):
    parent_row = c.execute('SELECT kind FROM groups WHERE id=?', (parent,)).fetchone()
    if not name or kind not in KINDS or (
        (parent is not None or PARENTS[kind]) and (
            not parent_row or parent_row['kind'] not in PARENTS[kind]
        )
    ):
        raise ValueError('グループ名と階層に合った親グループを指定してください。')
    if kind == 'organization' and org_type not in ORG_TYPES:
        raise ValueError('組織タイプを指定してください。')
    org_type = org_type if kind == 'organization' else None
    try:
        if gid is None:
            return c.execute('INSERT INTO groups(parent_id,kind,name,org_type) VALUES (?,?,?,?)',
                             (parent, kind, name, org_type)).lastrowid
        c.execute('UPDATE groups SET parent_id=?,name=?,org_type=? WHERE id=?',
                  (parent, name, org_type, gid))
    except sqlite3.IntegrityError as exc:
        raise ValueError('同名のグループ、または同じ組合の理事会がすでに登録されています。') from exc
    return gid


def paths(c):
    rows = {row['id']: dict(row) for row in c.execute('SELECT * FROM groups')}
    for row in rows.values():
        ancestors = []
        current = row
        while current:
            ancestors.append(current)
            current = rows.get(current['parent_id'])
        row['path'] = ' › '.join(node['name'] for node in reversed(ancestors))
        row['association_id'] = next((node['id'] for node in ancestors if node['kind'] == 'association'), None)
    return rows


def association_for(c, meeting):
    group = meeting['group_id']
    if not group and meeting['committee_id']:
        row = c.execute('SELECT group_id FROM committees WHERE id=?', (meeting['committee_id'],)).fetchone()
        group = row['group_id'] if row else None
    if group:
        return paths(c)[group]['association_id']
    return int(settings(c)['default_association'])


def display_cost(usd, config):
    if config['currency'] == 'USD':
        return f'${usd:,.4f}'
    return f'¥{usd * float(config["yen_per_usd"]):,.2f}'
