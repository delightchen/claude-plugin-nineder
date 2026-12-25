#!/usr/bin/env python3
"""#29410：跑完整的 sync.sh，網路換成假的 Redmine。用法：python3 test_published.py [sync.sh]"""
import io, json, os, shutil, subprocess, sys, tempfile
SYNC = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "sync.sh"))
FAKE = r'''
import io, json, re, urllib.request
ISSUES = json.load(open(__import__('os').environ['FAKE_ISSUES']))
def fake(req, timeout=None):
    u = req.full_url
    m = re.search(r'/issues/(\d+)\.json', u)
    if m:
        i = next(x for x in ISSUES if x['id'] == int(m[1])); v = i['custom_fields'][1]['value']
        d = {'issue': dict(i, attachments=[{'filename': f'SKILL-{v}.md', 'content_url': f'http://redmine.nineder.com/dl/{i["id"]}'}])}
        return io.BytesIO(json.dumps(d).encode())
    m = re.search(r'/dl/(\d+)', u)
    if m:
        i = next(x for x in ISSUES if x['id'] == int(m[1]))
        n, v = (c['value'] for c in i['custom_fields'])
        return io.BytesIO(f'---\nname: {n}\n---\n\n版本：{v}\n'.encode())
    items = ISSUES
    if 'status_id=3' in u: items = [x for x in items if x['status']['name'] == 'Resolved']
    p = re.search(r'project_id=(\d+)', u)
    if p: items = [x for x in items if x['project']['id'] == int(p[1])]
    return io.BytesIO(json.dumps({'issues': items, 'total_count': len(items)}).encode())
urllib.request.urlopen = fake
'''
def issue(i, name, status, pid=47, v='v2.0'):
    return {'id': i, 'project': {'id': pid, 'name': str(pid)}, 'status': {'name': status}, 'subject': name,
            'custom_fields': [{'id': 27, 'value': name}, {'id': 28, 'value': v}]}
ISSUES = [issue(1, 'pub-new', 'Published'), issue(2, 'res-upd', 'Resolved'), issue(3, 'pub-upd', 'Published'),
          issue(4, 'review', 'In Progress'), issue(5, 'gone', 'Cancelled'), issue(6, 'other-pub', 'Published', 9),
          issue(7, 'reused', 'Published', 9), issue(8, 'draft-new', 'New')]
def skill(home, n, v='v1.0'):
    d = f'{home}/.claude/skills/{n}'; os.makedirs(d, exist_ok=True)
    open(d + '/SKILL.md', 'w').write(f'---\nname: {n}\n---\n\n版本：{v}\n')
def ver(home, n):
    p = f'{home}/.claude/skills/{n}/SKILL.md'
    return open(p).read().split('版本：')[1].strip() if os.path.exists(p) else None
home = tempfile.mkdtemp()
src = open(SYNC).read().replace("<<'PY'\n", "<<'PY'\n" + FAKE, 1)
open(home + '/sync.sh', 'w').write(src)
for n in ('res-upd', 'pub-upd', 'review', 'gone', 'reused'): skill(home, n)
json.dump(ISSUES, open(home + '/i.json', 'w'))
json.dump([{'name': 'reused', 'issue_id': 99, 'status': 'Cancelled'}], open(home + '/reg.json', 'w'))
env = {'HOME': home, 'PATH': os.environ['PATH'], 'REDMINE_API_KEY': 'x', 'FAKE_ISSUES': home + '/i.json',
       'NINEDER_SKILL_DEPRECATED_REGISTRY_FILE': home + '/reg.json'}
run = lambda *a: subprocess.run(['bash', home + '/sync.sh', *a], env=env, capture_output=True, text=True).stdout
report = json.loads(run('--report'))
auto = run('--auto'); inst = run('--install', '6'); bad = run('--install', '8')
checks = {
    '47 Published 新票會安裝': ver(home, 'pub-new') == 'v2.0',
    '47 Resolved 照舊更新': ver(home, 'res-upd') == 'v2.0',
    '47 Published 會更新': ver(home, 'pub-upd') == 'v2.0',
    'In Progress 維持舊版': ver(home, 'review') == 'v1.0' and 'review 審查中' in auto,
    'Cancelled 會停用': ver(home, 'gone') is None,
    'Published 不被當成審查中': 'pub-upd 審查中' not in auto and 'pub-new 審查中' not in auto,
    '非 47 Published 出現在清單': {'other-pub', 'reused'} <= {x['name'] for x in report['others']},
    '非 47 Published 可 --install': ver(home, 'other-pub') == 'v2.0',
    '同名有 Published 票時不下架': ver(home, 'reused') == 'v1.0' and [x['name'] for x in report['registry_conflict']] == ['reused'],
    'New 票不能 --install': ver(home, 'draft-new') is None and '不是' in bad,
}
for k, v in checks.items(): print('PASS' if v else 'FAIL', k)
print(f'{sum(checks.values())}/{len(checks)}')
shutil.rmtree(home)
