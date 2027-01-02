"""Build deterministic, deduplicated text blocks from the normalized SeerAPI archive."""
import argparse
import base64
import gzip
import hashlib
import json
import re
import tarfile
import urllib.request
from collections import defaultdict
from pathlib import Path


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True).encode('utf-8')


def compact(value):
    if isinstance(value, dict):
        return {k: compact(v) for k, v in value.items() if k not in ('url', 'hash', 'learned_by_pet')}
    if isinstance(value, list):
        return [compact(v) for v in value]
    return value


def generate(archive, output, source_revision=''):
    records = {kind: {} for kind in ('pet', 'pet_advance', 'skill', 'soulmark')}
    pattern = re.compile(r'/data/v1/data/(pet|pet_advance|skill|soulmark)/(\d+)/index.json$')
    with tarfile.open(archive, 'r:gz') as bundle:
        for member in bundle:
            match = pattern.search(member.name)
            if not match or not member.isfile():
                continue
            row = json.load(bundle.extractfile(member))
            rid = int(match[2])
            if match[1] == 'skill' and isinstance(row.get('data'), dict):
                row = row['data'].get(str(rid)) or row['data'].get(rid)
            # Numeric skill page indexes also live here; only canonical records count.
            if not isinstance(row, dict) or row.get('id') != rid:
                continue
            records[match[1]][rid] = compact(row)
    for kind, minimum in (('pet', 4900), ('soulmark', 2000), ('skill', 27000)):
        if len(records[kind]) < minimum:
            raise ValueError(f'incomplete upstream {kind}: {len(records[kind])}')
    links = {}
    unresolved = []
    def refs(value):
        return [v['id'] for v in value or [] if isinstance(v, dict) and isinstance(v.get('id'), int)]
    for pid, pet in records['pet'].items():
        skills = {s['skill']['id'] for s in pet.get('skill', [])}
        marks = set(refs(pet.get('soulmark')))
        advance = records['pet_advance'].get((pet.get('advance') or {}).get('id'), {})
        skills.update(refs(advance.get('skill')))
        if advance.get('soulmark'):
            marks.add(advance['soulmark']['id'])
        pending = list(marks)
        while pending:
            mark = records['soulmark'].get(pending.pop(), {})
            for key in ('intensified_to', 'advance'):
                related = (mark.get(key) or {}).get('id')
                if related and related not in marks:
                    marks.add(related)
                    pending.append(related)
        if not skills.issubset(records['skill']) or not marks.issubset(records['soulmark']):
            unresolved.append({'pet': pid, 'skills': sorted(skills - records['skill'].keys()),
                               'soulmarks': sorted(marks - records['soulmark'].keys())})
        links[pid] = {'skills': sorted(skills), 'soulmarks': sorted(marks)}
    records['relations'] = links
    output = Path(output)
    (output / 'blocks').mkdir(parents=True, exist_ok=True)
    descriptors = []
    for kind in ('relations', 'soulmark', 'pet', 'pet_advance', 'skill'):
        buckets = defaultdict(dict)
        width = {'pet': 256, 'skill': 1024, 'soulmark': 128}.get(kind, 1000000)
        for rid, row in sorted(records[kind].items()):
            buckets[rid // width][rid] = row
        for bucket, rows in sorted(buckets.items()):
            body = encode({'kind': kind, 'records': rows})
            digest = hashlib.sha256(body).hexdigest()
            packed = encode({'gzip': base64.b64encode(gzip.compress(body, compresslevel=9, mtime=0)).decode('ascii')})
            payload_digest = hashlib.sha256(packed).hexdigest()
            path = f'blocks/{kind}-{bucket}-{payload_digest[:20]}.json'
            (output / path).write_bytes(packed)
            descriptors.append({'kind': kind, 'bucket': bucket, 'width': width, 'count': len(rows),
                                'sha256': digest, 'payload_sha256': payload_digest,
                                'bytes': len(packed), 'raw_bytes': len(body), 'path': path})
    version = hashlib.sha256(encode(descriptors)).hexdigest()
    manifest = {'schema': 1, 'version': version, 'source_revision': source_revision,
                'counts': {k: len(v) for k, v in records.items()}, 'blocks': descriptors,
                'unresolved': unresolved}
    # Reject accidental mass deletion before replacing an existing manifest.
    previous = output / 'manifest.json'
    if previous.exists():
        old = json.loads(previous.read_text(encoding='utf-8'))
        for kind, count in old['counts'].items():
            if manifest['counts'].get(kind, 0) < count:
                raise ValueError(f'upstream count decreased: {kind}; review before publishing')
    keep = {descriptor['path'] for descriptor in descriptors}
    blocks_dir = output / 'blocks'
    for old_block in blocks_dir.glob('*.json'):
        relative = old_block.relative_to(output).as_posix()
        if relative not in keep:
            old_block.unlink()
    previous.write_bytes(encode(manifest))
    print(json.dumps({'version': version, 'counts': manifest['counts'], 'blocks': len(descriptors),
                      'download_bytes': sum(d['bytes'] for d in descriptors),
                      'raw_bytes': sum(d['raw_bytes'] for d in descriptors),
                      'unresolved': unresolved}, ensure_ascii=True))
    return manifest


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--archive', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--source-revision', default='')
    parser.add_argument('--download', action='store_true')
    args = parser.parse_args()
    if args.download:
        url = 'https://codeload.github.com/SeerAPI/api-data/tar.gz/' + (args.source_revision or 'refs/heads/main')
        urllib.request.urlretrieve(url, args.archive)
    generate(args.archive, args.output, args.source_revision)
