"""Read models for the meeting list and detail summaries."""
from collections import defaultdict
from pathlib import Path


def load_meetings(c, user_id, meeting_id=None):
    return c.execute("""
        WITH costs AS (
            SELECT j.meeting_id, COUNT(u.id) AS usage_rows,
                   SUM(u.usd) AS usd, SUM(u.input_tokens) AS input_tokens, SUM(u.output_tokens) AS output_tokens,
                   SUM(CASE WHEN u.stage LIKE 'transcribe%' THEN u.usd ELSE 0 END) AS audio_usd,
                   SUM(CASE WHEN u.stage LIKE 'minutes%' AND u.input_chars IS NOT NULL
                            THEN u.usd ELSE 0 END) AS measured_text_usd,
                   SUM(CASE WHEN u.stage LIKE 'minutes%' AND u.input_chars IS NOT NULL
                            THEN u.input_chars+COALESCE(u.output_chars,0) ELSE 0 END) AS text_chars,
                   SUM(CASE WHEN u.stage LIKE 'minutes%' AND u.input_chars IS NULL THEN 1 ELSE 0 END) AS old_text_rows
              FROM jobs j JOIN usage u ON u.job_id=j.id GROUP BY j.meeting_id
        ), edits AS (
            SELECT meeting_id, MAX(CASE WHEN source IN ('手動修正','AI改訂') THEN number END) AS edit_number,
                   MAX(CASE WHEN source='訂正版開始' THEN number END) AS reopen_number
              FROM versions GROUP BY meeting_id
        )
        SELECT m.id,m.title,m.date,m.start,m.end,m.status,m.updated,m.audio,m.audio_name,m.duration,m.committee_id,
               LENGTH(m.transcript) AS transcript_chars, m.group_id, c.group_id AS roster_group,
               t.name AS meeting_type, v.id AS version_id, v.official, LENGTH(v.content) AS minutes_chars,
               published.id AS public_version_id,LENGTH(published.content) AS public_minutes_chars,
               COALESCE(edits.edit_number,0)>COALESCE(edits.reopen_number,0) AS revised,
               (fav.meeting_id IS NOT NULL) AS favorite, COALESCE(costs.usage_rows,0) AS usage_rows,
               COALESCE(costs.usd,0) AS usd, COALESCE(costs.audio_usd,0) AS audio_usd,
               COALESCE(costs.input_tokens,0) AS input_tokens, COALESCE(costs.output_tokens,0) AS output_tokens,
               COALESCE(costs.measured_text_usd,0) AS measured_text_usd,
               COALESCE(costs.text_chars,0) AS text_chars, COALESCE(costs.old_text_rows,0) AS old_text_rows
          FROM meetings m
          LEFT JOIN committees c ON c.id=m.committee_id
          LEFT JOIN meeting_types t ON t.id=m.type_id
          LEFT JOIN versions v ON v.id=(SELECT x.id FROM versions x WHERE x.meeting_id=m.id
                                      ORDER BY x.number DESC LIMIT 1)
          LEFT JOIN versions published ON published.id=(SELECT x.id FROM versions x WHERE x.meeting_id=m.id
                                      AND x.official=1 ORDER BY x.number DESC LIMIT 1)
          LEFT JOIN edits ON edits.meeting_id=m.id
          LEFT JOIN meeting_favorites fav ON fav.meeting_id=m.id AND fav.user_id=?
          LEFT JOIN costs ON costs.meeting_id=m.id
         WHERE (? IS NULL OR m.id=?)
    """, (user_id, meeting_id, meeting_id)).fetchall()


def audio_info(meeting, directory):
    if not meeting['audio']:
        return None, None
    path = directory / meeting['audio']
    name = meeting['audio_name'] or f'録音{Path(meeting["audio"]).suffix}'
    try:
        return name, path.stat().st_size
    except OSError:
        return name, None


def size_label(size):
    if size is None:
        return 'ファイルなし'
    if size < 1024:
        return f'{size:,} B'
    if size < 1024**2:
        return f'{size / 1024:,.1f} KiB'
    return f'{size / 1024**2:,.1f} MiB'


def meeting_stages(meeting):
    transcript = bool(meeting['transcript_chars'])
    draft = bool(meeting['version_id'])
    submitted = meeting['status'] == 'submitted' and bool(meeting['official'])
    revise = bool(meeting['revised'])
    states = [
        'done' if transcript else 'skipped' if draft and not meeting['audio'] else 'pending',
        'done' if draft else 'pending',
        'done' if revise else 'skipped' if submitted else 'pending',
        'done' if submitted else 'pending',
        'unavailable',
    ]
    if meeting['status'] in ('queued', 'processing', 'failed'):
        if draft:
            stage = 2
        elif transcript:
            stage = 1
        else:
            stage = 0
        states[stage] = meeting['status']
    return states


def group_tree(meetings, hierarchy, default_group):
    """Build paths only for visible meetings while keeping their within-group order."""
    by_group = defaultdict(list)
    children = defaultdict(dict)
    totals = defaultdict(int)
    for meeting in meetings:
        group = meeting.get('display_group', meeting['group_id'] or meeting['roster_group'] or default_group)
        by_group[group].append(meeting)
        while group is not None:
            parent = hierarchy[group]['parent_id']
            children[parent][group] = None
            totals[group] += 1
            group = parent
    return by_group, children, totals


def redact_meeting(row, access):
    item = dict(row)
    scope = access.meeting_group(item)
    rights = access.rights(scope)
    if not rights.read or (not rights.drafts and not item['public_version_id']):
        return None
    if not rights.drafts:
        item.update(status='submitted',version_id=item['public_version_id'],official=1,
                    minutes_chars=item['public_minutes_chars'],revised=False)
    if not rights.audio:
        item.update(audio='',audio_name='',duration=0)
    if not rights.transcript:
        item['transcript_chars']=0
    if not rights.update:
        item.update(usage_rows=0,usd=0)
    item['rights']=rights
    item['scope']=scope
    return item
