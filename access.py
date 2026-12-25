"""Scope and asset authorization for meetings, documents, and retrieval."""
from dataclasses import dataclass

from groups import paths, settings


@dataclass(frozen=True)
class Rights:
    read: bool = False
    update: bool = False
    drafts: bool = False
    transcript: bool = False
    audio: bool = False
    documents: bool = False


NONE = Rights()
ALL = Rights(True, True, True, True, True, True)


class Access:
    def __init__(self, c, user):
        self.user = dict(user)
        self.admin = self.user['role'] == 'admin'
        self.groups = paths(c)
        self.default_group = int(settings(c)['default_association'])
        self.grants = {row['group_id']: row for row in c.execute(
            'SELECT * FROM group_access WHERE user_id=?', (self.user['id'],))}
        self.committees = dict(c.execute('SELECT id,group_id FROM committees'))
        self._rights = {}

    def ancestors(self, group):
        while group in self.groups:
            yield group
            group = self.groups[group]['parent_id']

    def rights(self, group):
        if group not in self.groups:
            return NONE
        if self.admin:
            return ALL
        if group not in self._rights:
            grant = next((self.grants[gid] for gid in self.ancestors(group) if gid in self.grants), None)
            rights = NONE
            if grant and grant['mode']!='deny':
                update = grant['mode']=='update' and not self.user['read_only']
                rights = Rights(True, update, bool(grant['drafts']) or update, bool(grant['transcript']),
                                bool(grant['audio']), bool(grant['documents']))
            self._rights[group] = rights
        return self._rights[group]

    def meeting_group(self, meeting):
        return meeting['group_id'] or self.committees.get(meeting['committee_id']) or self.default_group

    def meeting(self, meeting):
        return self.rights(self.meeting_group(meeting))

    def document_group(self, document, meeting=None):
        return document['group_id'] or (self.meeting_group(meeting) if meeting else document['association_id'])

    def document(self, document, meeting=None, has_official=False):
        group = self.document_group(document, meeting)
        if self.groups.get(group, {}).get('association_id') != document['association_id']:
            return False
        rights = self.rights(group)
        if not rights.documents or (document['visibility']=='draft' and not rights.drafts):
            return False
        if meeting:
            meeting_rights = self.meeting(meeting)
            if not meeting_rights.documents or not (meeting_rights.drafts or has_official):
                return False
            if document['visibility']=='draft' and not meeting_rights.drafts:
                return False
        return True

    def navigation_groups(self):
        return {ancestor for group in self.groups if self.rights(group).read
                for ancestor in self.ancestors(group)}

    def can_create(self):
        return any(self.rights(group).update for group in self.groups
                   if self.groups[group]['kind']!='federation')


def visible_documents(c, access, meeting_id=None):
    """Authorize each source before loading any of its text."""
    meetings = {row['id']: row for row in c.execute('SELECT id,group_id,committee_id FROM meetings')}
    official = {row['meeting_id'] for row in c.execute('SELECT DISTINCT meeting_id FROM versions WHERE official=1')}
    documents = c.execute("""SELECT d.id,d.title,d.kind,d.filename,d.path,d.association_id,d.group_id,
                                    d.meeting_id,d.visibility,LENGTH(d.content) AS chars,g.name AS association
                               FROM documents d LEFT JOIN groups g ON g.id=d.association_id
                              WHERE (? IS NULL OR d.meeting_id=?) ORDER BY d.id DESC""",
                          (meeting_id,meeting_id))
    return [row for row in documents if access.document(row,meetings.get(row['meeting_id']),
                                                        row['meeting_id'] in official)]


def visible_minutes(c, access):
    """One readable version per meeting, preferring the last official version."""
    for meeting in c.execute('SELECT id,title,date,group_id,committee_id FROM meetings'):
        rights = access.meeting(meeting)
        if not rights.read:
            continue
        version = c.execute("""SELECT id,official FROM versions
                                WHERE meeting_id=? AND (official=1 OR ?)
                                ORDER BY official DESC,number DESC LIMIT 1""",
                            (meeting['id'],rights.drafts)).fetchone()
        if version:
            yield meeting,version


def may_process(access, meeting, kind):
    rights=access.meeting(meeting)
    if not rights.update or (meeting['transcript'] and not rights.transcript):
        return False
    if not meeting['transcript'] and meeting['audio'] and not rights.audio:
        return False
    return rights.drafts if kind=='revise' else True
