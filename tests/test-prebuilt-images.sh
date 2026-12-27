#!/usr/bin/env bash
set -Eeuo pipefail
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
WORK=$(mktemp -d)
trap 'rm -rf -- "$WORK"' EXIT
mkdir -p "$WORK/cli/.local" "$WORK/bin"
cp "$ROOT/ops.sh" "$WORK/cli/ops.sh"
printf 'all: {}\n' >"$WORK/cli/.local/inventory.yml"
export IMAGE_FIXTURE_LOG="$WORK/docker.log"
cat >"$WORK/bin/docker" <<'MOCK'
#!/usr/bin/env bash
set -Eeuo pipefail
for argument in "$@"; do printf '%s\t' "${argument//$'\n'/\\n}" >>"$IMAGE_FIXTURE_LOG"; done
printf '\n' >>"$IMAGE_FIXTURE_LOG"
if [[ "$1 ${2:-}" == 'image inspect' ]]; then
  [[ ${IMAGE_FIXTURE_CACHED:-false} == true ]]
elif [[ "$1 ${2:-} ${3:-} ${4:-} ${5:-} ${6:-}" == 'compose --env-file .env config --format json' ]]; then
  printf '{"services":{"postgres":{"image":"%s"}}}\n' "$IMAGE_FIXTURE_CONFIG_IMAGE"
fi
MOCK
chmod +x "$WORK/bin/docker"
export PATH="$WORK/bin:$PATH"
digest=$(printf '%064d' 1)
export HA_TOOLS_IMAGE="registry.example.com/ha/tools@sha256:$digest"
bash "$WORK/cli/ops.sh" plan
grep -Fq $'pull\t'"$HA_TOOLS_IMAGE" "$IMAGE_FIXTURE_LOG"
! grep -q '^build' "$IMAGE_FIXTURE_LOG"
export IMAGE_FIXTURE_CACHED=true
: >"$IMAGE_FIXTURE_LOG"
bash "$WORK/cli/ops.sh" plan
! grep -q '^pull' "$IMAGE_FIXTURE_LOG"
bash "$WORK/cli/ops.sh" tools
grep -Fq $'pull\t'"$HA_TOOLS_IMAGE" "$IMAGE_FIXTURE_LOG"
! grep -q '^build' "$IMAGE_FIXTURE_LOG"
for image in 'registry.example.com/ha/tools:latest' \
  "registry.example.com/ha/tools@sha256:$digest unsafe" \
  "user:password@registry.example.com/ha/tools@sha256:$digest"; do
  : >"$IMAGE_FIXTURE_LOG"
  if HA_TOOLS_IMAGE="$image" bash "$WORK/cli/ops.sh" tools >"$WORK/rejected.log" 2>&1; then
    echo 'An unsafe or mutable controller image was accepted' >&2; exit 1
  fi
  grep -q 'Registry HA_TOOLS_IMAGE must use a sha256 digest' "$WORK/rejected.log"
  [[ ! -s "$IMAGE_FIXTURE_LOG" ]]
done
unset HA_TOOLS_IMAGE
: >"$IMAGE_FIXTURE_LOG"
bash "$WORK/cli/ops.sh" tools
grep -q '^build' "$IMAGE_FIXTURE_LOG"
! grep -q '^pull' "$IMAGE_FIXTURE_LOG"
echo 'PASS: controller pulls immutable remote images, keeps cached digests and retains source builds'

python3 - "$ROOT" "$WORK" <<'PY'
import json, os, pathlib, shutil, sys, yaml
from jinja2 import Environment, StrictUndefined
root, work = map(pathlib.Path, sys.argv[1:])
roles = work/'roles'
roles.mkdir()
shutil.copytree(root/'ansible/roles/cluster', roles/'cluster')
shutil.copytree(root/'images/postgres', work/'source/images/postgres')
(work/'source/config').mkdir()
shutil.copyfile(root/'config/versions.env', work/'source/config/versions.env')
# Keep the Ansible tasks intact. Only replace the node-side probe in the fixture.
probe = roles/'cluster/files/probe-postgres-image.py'
probe.parent.mkdir(exist_ok=True)
probe.write_text(r'''import json, os, pathlib, sys
log = pathlib.Path(os.environ['IMAGE_FIXTURE_LOG'])
attempt = sum(line.startswith('probe\t') for line in log.read_text().splitlines())
with log.open('a') as stream:
    print('probe', *sys.argv[1:], sep='\t', file=stream)
raise SystemExit(json.loads(os.environ['IMAGE_FIXTURE_PROBES'])[attempt])
''')
(work/'inventory.yml').write_text(yaml.safe_dump({'all':{'hosts':{'fixture':{
    'ansible_connection':'local',
    'ansible_python_interpreter':'{{ ansible_playbook_python }}'}}}}))
valid = 'registry.example.com/ha/postgres@sha256:'+'a'*64
namespaces = {'prebuilt_mirror': 'registry.example.com:5443/team/pg',
              'bad_mirror': 'registry.example.com/team\nETCD_IMAGE=other'}
# Probe results in order: 0 valid, 10 absent, 11 mismatched, 1 fatal.
# An empty sequence means input validation must fail before invoking Docker.
cases = [('source_default','source','',[10,0],'build'),
         ('source_ustc','source','',[10,0],'build'),
         ('source_tuna','source','',[10,0],'build'),
         ('bad_download_source','source','',[],None),
         ('source_tag','source','custom-ha:v1',[10,0],'build'),
         ('source_cached','source','',[0],None),
         ('source_tag_cached','source','custom-ha:v1',[0],None),
         ('source_stale','source','',[11,0],'build'),
         ('source_invalid_rebuild','source','',[11,11],'build'),
         ('source_daemon_failure','source','',[1],None),
         ('prebuilt','prebuilt',valid,[10,0],'pull'),
         ('prebuilt_cached','prebuilt',valid,[0],None),
         ('prebuilt_mismatch','prebuilt',valid,[11],None),
         ('prebuilt_invalid_pull','prebuilt',valid,[10,11],'pull'),
         ('prebuilt_daemon_failure','prebuilt',valid,[1],None),
         ('prebuilt_mirror','prebuilt',valid,[10,0],'pull'),
         ('bad_mirror','prebuilt',valid,[],None),
         ('prebuilt_port','prebuilt','localhost:5000/ha/postgres:v1@sha256:'+'b'*64,[10,0],'pull'),
         ('prebuilt_tag','prebuilt','registry.example.com/ha/postgres:latest',[],None),
         ('prebuilt_missing','prebuilt','',[],None),
         ('prebuilt_credentials','prebuilt','user:password@'+valid,[],None),
         ('prebuilt_newline','prebuilt',valid+'\nENV=unsafe',[],None),
         ('prebuilt_local','prebuilt','ha/postgres@sha256:'+'a'*64,[],None),
         ('source_digest','source',valid,[],None),
         ('unknown_mode','guess','',[],None)]
for name, mode, image, probes, action in cases:
    directory = work/name
    directory.mkdir()
    play = [dict(name='Exercise production image preparation',hosts='fixture',gather_facts=False,
        environment=dict(PATH=os.environ['PATH']),
        vars=dict(project_root=str(work/'source'),deployment_root=str(directory),
            postgres_image_mode=mode,postgres_ha_image=image,
            **({'core_image_namespace': namespaces[name]} if name in namespaces else {}),
            download_source={'source_ustc': 'ustc', 'source_tuna': 'tuna',
                             'bad_download_source': 'auto'}.get(name, 'official')),
        tasks=[dict(name='Execute image preparation',**{'ansible.builtin.include_role':dict(
            name='cluster',tasks_from='prepare-image')})])]
    (work/(name+'.yml')).write_text(yaml.safe_dump(play))
(work/'cases.json').write_text(json.dumps(cases))
defaults = yaml.safe_load((root/'ansible/roles/cluster/defaults/main.yml').read_text())
template = Environment(undefined=StrictUndefined).from_string(
    (root/'ansible/roles/cluster/templates/node.env.j2').read_text())
for name, mode, image, probes, action in cases:
    if not probes:
        continue
    variables = dict(defaults,postgres_image_mode=mode,postgres_ha_image=image,download_source='ustc',
        project_root=str(root),inventory_hostname='fixture',groups={'core_nodes':['fixture']},
        node_name='fixture',node_ip='192.0.2.11',data_root='/mnt/test/one-postgres-ha')
    variables['lookup'] = lambda plugin, path: pathlib.Path(path).read_text()
    if name in namespaces:
        variables['core_image_namespace'] = namespaces[name]
    rendered = template.render(**variables)
    settings = [line for line in rendered.splitlines() if line.startswith('POSTGRES_HA_IMAGE=')]
    assert len(settings)==1, (name,settings)
    expected = image or 'one-postgres-ha:pg17.12-patroni4.1.5'
    assert settings[0]=='POSTGRES_HA_IMAGE='+expected, (name,settings)
    assert rendered.splitlines().count('HA_DOWNLOAD_SOURCE=ustc') == 1
    pins = (root/'config/versions.env').read_text().splitlines()
    for key, repo in [('ETCD_IMAGE','etcd'), ('HAPROXY_IMAGE','haproxy')]:
        pin, = (line for line in pins if line.startswith(key+'='))
        expected = key+'='+namespaces[name]+'/'+repo+'@'+pin.split('@')[1] if name in namespaces else pin
        assert [line for line in rendered.splitlines() if line.startswith(key+'=')] == [expected]
# Both initial and online replica deployments must share the production selector.
deploy = yaml.safe_load((root/'ansible/deploy.yml').read_text())
assert any(task.get('ansible.builtin.include_role',{}).get('tasks_from')=='prepare-image'
           for play in deploy for task in play.get('post_tasks',[]))
join = yaml.safe_load((root/'ansible/roles/cluster/tasks/join-replica.yml').read_text())
assert any(task.get('ansible.builtin.include_tasks')=='prepare-image.yml'
           for task in join[0]['block'])
# Compose must not pull a mutable tag after the probe, including at switchover.
paths = [root/'ansible/deploy.yml'] + list((root/'ansible/roles/cluster/tasks').glob('*.yml'))
starts = set()
for path in paths:
    for line in path.read_text().splitlines():
        if 'argv: [docker, compose,' in line and ', up,' in line and line.endswith(', postgres]'):
            argv = yaml.safe_load(line)['argv']
            assert '--no-build' in argv and argv[argv.index('--pull')+1]=='never', path
            starts.add(path.stem)
assert {'deploy','join-replica','start-postgres','update-replica','update-primary-after-switch'} <= starts
PY
export ANSIBLE_CONFIG="$ROOT/ansible/ansible.cfg" ANSIBLE_ROLES_PATH="$WORK/roles"
python3 - "$WORK" <<'PY'
import json, os, pathlib, subprocess, sys
work = pathlib.Path(sys.argv[1])
pins = dict(line.split('=',1) for line in (work/'source/config/versions.env').read_text().splitlines()
            if line and not line.startswith('#'))
for name, mode, image, probes, action in json.loads((work/'cases.json').read_text()):
    log = work/'docker.log'
    log.write_text('')
    environment = os.environ.copy()
    reference = image or pins['POSTGRES_HA_IMAGE']
    environment['IMAGE_FIXTURE_CONFIG_IMAGE'] = reference
    environment['IMAGE_FIXTURE_PROBES'] = json.dumps(probes)
    result = subprocess.run(['ansible-playbook','-i',str(work/'inventory.yml'),str(work/(name+'.yml'))],
        stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,env=environment)
    accepted = bool(probes) and probes[-1] == 0
    if (result.returncode==0) != accepted:
        print(result.stdout, file=sys.stderr)
        raise SystemExit('Unexpected image gate outcome: '+name)
    commands = [line.split('\t') for line in log.read_text().splitlines()]
    if probes:
        compose = ['compose','--env-file','.env']
        probe = ['probe',reference,mode,'aarch64',pins['POSTGRES_VERSION'],pins['PATRONI_VERSION']]
        expected = [compose+['config','--format','json',''],probe]
        if action:
            expected.extend([compose+[action,'postgres',''],probe])
        assert commands == expected, (name,commands,expected)
        assert (work/name/'images/postgres/Dockerfile').exists()==(mode=='source'), name
    else:
        assert not commands and not (work/name/'images').exists(), name
    print('PASS: production image selection '+name)
PY
