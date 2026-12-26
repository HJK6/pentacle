"""Managed file upload and a single delegated assistant.publish operation.

The path guard is location-based, not a content secret detector. Receipts are
lookup carriers; publication authority and provenance remain daemon-owned.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import sys

from .send_boundary import ServiceCredentialUnavailable, configured_token_file_paths

from _shared.chat_attachment_types import (
    ATTACHMENT_MAX_BYTES, CHAT_ATTACHMENT_PURPOSE, AttachmentError,
    sanitized_filename, validated_media_type,
)
from _shared.chat_video_types import PIECE_MAX_BYTES, is_video_id, is_video_name, video_filename

_RECEIPT_FIELDS = ('upload_id', 'blob_sha', 'bytes', 'media_type', 'filename',
    'uploader', 'generation', 'uploaded_at', 'auth_kind', 'seat_stream_id',
    'seat_generation', 'credential_id', 'assistant_scope')
_SECRET_DIRS = ('.ssh', '.aws', '.gnupg', '.azure', '.kube', '.agent-orch',
    '.config/pentacle-stream', '.config/pentacle', '.config/agent-orch',
    '.config/dot', '.config/gcloud', '.config/gh', '.config/op',
    'Library/Keychains')
_SENTENCES = {'video_required': 'Only an MP4 or MOV video goes to --own or --thread.'}


class _ShipmentSelection(argparse.Action):
    def __call__(self, parser, namespace, value, option_string=None):
        spec, sep, identity = value.partition("=")
        selected = dict(getattr(namespace, self.dest, None) or {})
        if not sep or not spec or not identity.strip() or spec in selected:
            raise argparse.ArgumentError(self, "supply one SPEC=VALUE per shipment")
        selected[spec] = identity
        setattr(namespace, self.dest, selected)


def promise_options(parser):
    parser.add_argument("--owes", help="Open a promise in a standalone post")
    parser.add_argument("--updates", help="Promise ID receiving a delay and new time")
    parser.add_argument("--closes", action="append", help="Promise ID delivered by this new post")
    parser.add_argument("--owes-due", help="Next update, as a positive duration or an offset timestamp")
    parser.add_argument("--expected-revision", type=int, help="Current promise revision")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--owes-spec", action="append", help="Require accepted work for this spec")
    target.add_argument("--owes-lane")
    parser.add_argument("--owes-shipped", action="append", help="Require deployment of this spec")
    parser.add_argument("--owes-message-only", action="store_true", help="Record a follow-up with no work requirement")

    parser.add_argument("--owes-candidate", dest="owes_candidates", action=_ShipmentSelection,
                        metavar="SPEC=BUILD", help="Pin the promised build for a shipped requirement")
    parser.add_argument("--shipment-report", dest="shipment_reports", action=_ShipmentSelection,
                        metavar="SPEC=REPORT", help="Identify the deployment receipt for the result")


def owed_targets(args):
    """Work links for a publication: one spec stays a string so an older daemon reads it; more become a list."""
    payload = {}
    for field in ('owes_spec', 'owes_shipped'):
        values = getattr(args, field, None)
        if values:
            payload[field] = values[0] if field == 'owes_spec' and len(values) == 1 else list(values)
    for field in ('owes_candidates', 'shipment_reports'):
        if getattr(args, field, None):
            payload[field] = getattr(args, field)
    if getattr(args, 'owes_message_only', False):
        payload['owes_kind'] = 'message'
    return payload


#: What only a publication to the assistant chat can carry.
_PUBLICATION_OPTIONS = ('note_type', 'ref', 'why', 'tags', 'none_reason', 'reply_to_question_id', 'response_state',
    'evidence_refs_json', 'owes', 'owes_due', 'owes_lane', 'closes', 'updates', 'expected_revision')


def _nonempty(value, limit=512):
    return isinstance(value, str) and 0 < len(value) <= limit and value == value.strip() and not any(ord(c) < 32 or ord(c) == 127 for c in value)


def _upload_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value):
        raise AttachmentError('upload_id_invalid')
    return value


def guarded_path(value):
    """Check lexical and canonical locations before opening; never read secrets."""
    lexical = Path(os.path.abspath(Path(value).expanduser()))
    canonical = lexical.resolve(strict=True)
    home = Path.home()
    roots = [home / p for p in _SECRET_DIRS]
    xdg = os.environ.get('XDG_CONFIG_HOME')
    if xdg:
        roots += [Path(xdg).expanduser() / p for p in ('pentacle-stream', 'pentacle', 'agent-orch', 'dot', 'gcloud', 'gh', 'op')]
    explicit = configured_token_file_paths() + [Path(os.environ[k]).expanduser() for k in
        ('AWS_SHARED_CREDENTIALS_FILE',
         'AWS_CONFIG_FILE', 'GOOGLE_APPLICATION_CREDENTIALS')
        if os.environ.get(k)]
    explicit += [Path(value).expanduser() for value in
                 os.environ.get('KUBECONFIG', '').split(os.pathsep) if value]
    for candidate in (lexical, canonical):
        if any(candidate == root or candidate.is_relative_to(root) or
               candidate == root.resolve() or candidate.is_relative_to(root.resolve()) for root in roots):
            raise AttachmentError('secret_path_refused')
        if any(candidate == p.absolute() or candidate == p.resolve() for p in explicit):
            raise AttachmentError('secret_path_refused')
        if candidate.name == '.env' or candidate.name.startswith('.env.'):
            raise AttachmentError('secret_path_refused')
    return canonical


@contextmanager
def guarded_open(value):
    """The regular file at a checked path, open for reading."""
    path = guarded_path(value)
    # Walk resolved components using directory descriptors. Replacing a parent
    # with a symlink between validation and open fails closed.
    directory = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in path.parts[1:-1]:
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    with os.fdopen(fd, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise AttachmentError('file_not_regular')
        yield handle


def _file_state(handle):
    found = os.fstat(handle.fileno())
    return found.st_size, found.st_mtime_ns, found.st_ctime_ns


def bounded_read(value, limit):
    with guarded_open(value) as handle:
        before = _file_state(handle)
        if before[0] > limit:
            raise AttachmentError('attachment_too_large')
        data = handle.read(limit + 1)
        if len(data) > limit:
            raise AttachmentError('attachment_too_large')
        if _file_state(handle) != before:
            raise AttachmentError('file_changed')
    return data


def _upload_video(args, filename, load_config, upload_video_once):
    """Send a film from its one open file, a piece at a time. The daemon judges and prepares it."""
    with guarded_open(args.path) as handle:
        before = _file_state(handle)
        if not before[0]:
            raise AttachmentError('empty_file')

        def pieces():
            handle.seek(0)
            while piece := handle.read(PIECE_MAX_BYTES):
                yield piece
            # Raised before the upload is finished, so a mixed film is never kept.
            if _file_state(handle) != before:
                raise AttachmentError('file_changed')

        def digest():
            handle.seek(0)
            return hashlib.file_digest(handle, 'sha256').hexdigest()
        # A retry with the same request ID finds the same film, so its message stays the same too.
        return asyncio.run(upload_video_once(load_config(), pieces, size=before[0], filename=filename, digest=digest,
            request_key=getattr(args, 'upload_request_id', None) or getattr(args, 'request_id', None),
            timeout=args.timeout))


def _refused(kind, response, **fields):
    """A refusal line. The daemon's words about a video are made to be shown, others are not echoed."""
    code = response.get('error_code') if isinstance(response, dict) else None
    if not isinstance(code, str) or not re.fullmatch(r'[a-z_]{1,80}', code):
        code = 'send_failed'
    if code.startswith('chat_video_') and isinstance(response.get('error'), str):
        fields['error'] = response['error'][:200]
    _print({'type': kind, 'error_code': code, **fields})
    return 1


def _post_video(args, upload_id, config, assistant_once):
    """A film in the seat's own chat, or in a thread it leads."""
    request_id, caption = args.request_id or 'send-file:' + upload_id, args.caption.strip()
    if args.own:
        payload = {'type': 'chat_video.post', 'request_id': request_id, 'video_id': upload_id, 'caption': caption}
    else:
        payload = {'type': 'thread_ledger.thread.post', 'thread_id': args.thread, 'message': caption,
                   'key': 'video:' + hashlib.sha256(request_id.encode()).hexdigest(), 'attachment_ids': [upload_id]}
    response = asyncio.run(assistant_once(config, payload, timeout=args.timeout))
    if not isinstance(response, dict) or response.get('type') != payload['type'] + '.ok':
        return _refused(payload['type'] + '.error', response, upload_id=upload_id)
    _print({'type': response['type'], 'upload_id': upload_id,
            **{field: response[field] for field in ('event_id', 'duplicate', 'publication_key') if field in response}})
    return 0


def receipt_upload_id(value):
    if len(value) > 65536:
        raise AttachmentError('receipt_invalid')
    if value.lstrip().startswith('{'):
        raw = value
    else:
        raw = bounded_read(value, 65536).decode('utf-8')
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise AttachmentError('receipt_invalid')
    return _upload_id(obj.get('upload_id'))


def checked_receipt(response, data, filename, media_type):
    if not isinstance(response, dict):
        raise AttachmentError('upload_receipt_invalid')
    _upload_id(response.get('upload_id'))
    expected = {'blob_sha': hashlib.sha256(data).hexdigest(), 'bytes': len(data),
                'filename': filename, 'media_type': media_type}
    if any(response.get(k) != v for k, v in expected.items()) or type(response.get('bytes')) is not int:
        raise AttachmentError('upload_receipt_mismatch')
    if any(k not in response for k in _RECEIPT_FIELDS) or not _nonempty(response.get('uploader')):
        raise AttachmentError('upload_receipt_invalid')
    kind = response['auth_kind']
    if kind == 'seat':
        if response['seat_stream_id'] != response['uploader'] or not _nonempty(response['generation']) or response['generation'] != response['seat_generation']:
            raise AttachmentError('upload_receipt_invalid')
    elif kind in ('scoped', 'operator'):
        if any(response[k] is not None for k in ('generation', 'seat_generation', 'seat_stream_id')) or not _nonempty(response['credential_id']):
            raise AttachmentError('upload_receipt_invalid')
    else:
        raise AttachmentError('upload_receipt_invalid')
    try:
        if not _nonempty(response['uploaded_at']) or datetime.fromisoformat(response['uploaded_at'].replace('Z', '+00:00')).utcoffset() is None:
            raise ValueError()
    except (TypeError, ValueError):
        raise AttachmentError('upload_receipt_invalid') from None
    return {k: response[k] for k in _RECEIPT_FIELDS}


def _print(value):
    print(json.dumps(value, separators=(',', ':')))


def run(args, *, load_config, upload_blob_once, assistant_once, upload_video_once=None):
    try:
        sources = [getattr(args, k, None) for k in ('path', 'upload_id', 'from_receipt')]
        # A link to a catalog dashboard may be published with no file.
        bare_link = getattr(args, 'dashboard_link', None) is not None and not any(v is not None for v in sources)
        if sum(v is not None for v in sources) != 1 and not bare_link:
            raise AttachmentError('file_source_required')
        target = getattr(args, 'to', None)
        proactive = getattr(args, 'proactive', False)
        thread = getattr(args, 'thread', None)
        placed = getattr(args, 'own', False) or thread is not None
        correlation = {k: getattr(args, k, None) for k in
            ('dispatch_id', 'reply_to_message_id', 'publish_kind', 'request_id')}
        selector = getattr(args, 'reply_set', None)
        subset = getattr(args, 'reply_subset', None)
        if selector is not None or subset is not None:
            if proactive or not target or not _nonempty(selector):
                raise AttachmentError('publish_correlation_invalid')
            correlation['reply_set'] = selector
            if subset is not None:
                correlation['reply_subset'] = subset
        if proactive:
            if not target:
                raise AttachmentError('publish_target_required')
            # No correlation keys at all: the daemon binds a proactive publish to the current seat.
            correlation_ids = [correlation.pop('dispatch_id'), correlation.pop('reply_to_message_id'),
                getattr(args, 'reply_to_question_id', None), getattr(args, 'evidence_refs_json', None)]
            correlation['publish_kind'] = correlation['publish_kind'] or 'status'
            if (not _nonempty(target) or any(v is not None for v in correlation_ids)
                    or correlation['publish_kind'] not in ('prose', 'status')):
                raise AttachmentError('proactive_fields_invalid')
            if correlation['request_id'] is not None and not _nonempty(correlation['request_id'], 1024):
                raise AttachmentError('publish_request_id_required')
        elif target:
            if not _nonempty(target) or any(not _nonempty(correlation[k]) for k in ('dispatch_id', 'reply_to_message_id', 'publish_kind')):
                raise AttachmentError('publish_correlation_required')
            if correlation['publish_kind'] not in ('prose', 'question', 'result', 'status'):
                raise AttachmentError('publish_kind_invalid')
            if not correlation['request_id'] and correlation['publish_kind'] == 'prose':
                correlation['request_id'] = 'publish:' + correlation['dispatch_id']
            if not _nonempty(correlation['request_id'], 1024):
                raise AttachmentError('publish_request_id_required')
        elif placed:
            if thread is not None and not re.fullmatch(r'thr-[0-9a-f]{32}', thread):
                raise AttachmentError('thread_id_invalid')
            if (any(correlation[k] for k in ('dispatch_id', 'reply_to_message_id', 'publish_kind')) or owed_targets(args)
                    or any(getattr(args, k, None) is not None for k in _PUBLICATION_OPTIONS)):
                raise AttachmentError('publish_options_invalid')
            if correlation['request_id'] is not None and not _nonempty(correlation['request_id'], 256):
                raise AttachmentError('publish_request_id_required')
        elif any(correlation.values()) or not args.path:
            raise AttachmentError('publish_target_required')
        evidence = None
        if getattr(args, 'evidence_refs_json', None):
            evidence = json.loads(args.evidence_refs_json)
            if not isinstance(evidence, list) or len(evidence) > 16 or any(not _nonempty(v) for v in evidence) or len(set(evidence)) != len(evidence):
                raise AttachmentError('publish_evidence_invalid')
            if not target:
                raise AttachmentError('publish_target_required')
        data = video = None
        if args.path and is_video_name(args.path) and upload_video_once is not None:
            video = video_filename(Path(args.path).name)
        elif placed and (args.path or not is_video_id(
                receipt_upload_id(args.from_receipt) if args.from_receipt else args.upload_id)):
            raise AttachmentError('video_required')
        if video:
            response = _upload_video(args, video, load_config, upload_video_once)
            film = response.get('video') if isinstance(response, dict) and response.get('state') == 'ready' else None
            if not isinstance(film, dict):
                return _refused('send_file.error', response)
            upload_id = _upload_id(film.get('upload_id'))
            # Like a file's receipt, it survives a later publish refusal.
            _print({'upload_id': upload_id, **{k: film.get(k) for k in ('filename', 'mime', 'size', 'duration_ms', 'width', 'height')}})
        elif args.path:
            filename = sanitized_filename(Path(args.path).name)
            data = bounded_read(args.path, ATTACHMENT_MAX_BYTES)
            if not data:
                raise AttachmentError('empty_file')
            mime = validated_media_type(filename, data[:16])
            expected_sha = getattr(args, 'expected_image_sha', None)
            if expected_sha is not None and (mime != 'image/png' or hashlib.sha256(data).hexdigest() != expected_sha):
                raise AttachmentError('dashboard_link_png_required')
        elif bare_link:
            upload_id = None
        else:
            upload_id = receipt_upload_id(args.from_receipt) if args.from_receipt else _upload_id(args.upload_id)
        config = load_config()
        if placed:
            return _post_video(args, upload_id, config, assistant_once)
        if data is not None:
            response = asyncio.run(upload_blob_once(config, data, timeout=args.timeout,
                purpose=CHAT_ATTACHMENT_PURPOSE, filename=filename,
                request_id=getattr(args, 'upload_request_id', None)))
            if not isinstance(response, dict) or response.get('type') != 'upload_blob.ok':
                _print({'type': 'send_file.error', 'error_code': 'upload_failed'})
                return 1
            verified = checked_receipt(response, data, filename, mime)
            _print(verified)  # Durable handoff survives a later publish refusal.
            upload_id = verified['upload_id']
        if not target:
            return 0
        if proactive and not correlation['request_id']:
            correlation['request_id'] = 'send-file:' + upload_id
        payload = dict(type='assistant.publish', composite_stream_id=target,
            **correlation, message=getattr(args, 'caption', '') or '',
            attachment_ids=[upload_id] if upload_id else [])
        dashboard_link = getattr(args, 'dashboard_link', None)
        if dashboard_link is not None:
            payload['dashboard_link'] = dashboard_link
        for field in ('note_type', 'ref'):
            if getattr(args, field, None) is not None:
                payload[field] = getattr(args, field)
        if getattr(args, 'why', None) is not None:
            payload['note_reason'] = args.why
        for field in ('owes', 'owes_due', 'owes_lane', 'closes', 'updates', 'expected_revision'):
            if getattr(args, field, None) is not None:
                payload[field] = getattr(args, field)
        payload.update(owed_targets(args))
        for field in ('reply_to_question_id', 'response_state'):
            if getattr(args, field, None):
                payload[field] = getattr(args, field)
        if not proactive and correlation['publish_kind'] == 'prose' and 'response_state' not in payload:
            payload['response_state'] = 'final'
        if evidence is not None:
            payload['evidence_refs'] = evidence
        if getattr(args, 'tags', None):
            payload['tags'] = args.tags
        if getattr(args, 'none_reason', None) is not None:
            payload['none_reason'] = args.none_reason
        response = asyncio.run(assistant_once(config, payload, timeout=args.timeout))
        # Never echo arbitrary server text or advisory receipt fields.
        if isinstance(response, dict) and response.get('type') == 'assistant.publish.ok':
            result = {'type': 'assistant.publish.ok', 'request_id': correlation['request_id'], 'upload_id': upload_id}
            if type(response.get('event_id')) is int:
                result['event_id'] = response['event_id']
            if type(response.get('duplicate')) is bool:
                result['duplicate'] = response['duplicate']
            if type(response.get('deferred_filing')) is bool and type(response.get('deferred_pending')) is int:
                result.update(deferred_filing=response['deferred_filing'], deferred_pending=response['deferred_pending'])
            for field in ('closed_dispatch_ids', 'reply_to_message_ids'):
                ids = response.get(field)
                if isinstance(ids, list) and all(isinstance(i, str) and re.fullmatch(r'[A-Za-z0-9_.:-]+', i)
                                                 for i in ids):
                    result[field] = ids
            owed_id = response.get('owed_id')
            if owed_id is None and 'owed_id' in response:
                result['owed_id'] = None
            elif isinstance(owed_id, str) and re.fullmatch(r'owed-[0-9a-f]{12}', owed_id):
                result['owed_id'] = owed_id
                when, revision = response.get('next_check_in'), response.get('revision')
                if (isinstance(when, str) and re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z', when)
                        and type(revision) is int and revision > 0):
                    try:
                        datetime.fromisoformat(when)
                    except ValueError:
                        pass
                    else:
                        result.update(next_check_in=when, revision=revision)
            closed = response.get('closed_owed_ids')
            if isinstance(closed, list) and all(isinstance(i, str) and re.fullmatch(r'owed-[0-9a-f]{12}', i) for i in closed):
                result['closed_owed_ids'] = closed
            for field in ('tags', 'tags_unresolved'):
                value = response.get(field)
                if field == 'tags_unresolved' and field in response and value is None:
                    result[field] = None
                elif isinstance(value, list) and all(isinstance(item, str) and (
                        item in {'none', 'management', 'idea', 'issue', 'general_question'}
                        or re.fullmatch(r'[^\x00-\x1f\x7f:,]+:[A-Za-z0-9_.:-]+', item))
                        for item in value):
                    result[field] = value
            _print(result)
            return 0
        code = response.get('error_code') if isinstance(response, dict) else None
        if code in ('scope_denied', 'assistant_publish_unauthorized'):
            code = 'publish_not_authorized'
        elif code == 'assistant_publish_conflict':
            code = 'publish_replay_conflict'
        safe = code if code in ('publish_not_authorized', 'upload_unknown', 'blob_unknown',
            'attachment_invalid', 'publish_correlation_invalid', 'publish_replay_conflict',
            'thread_writer_upgrade_required', 'thread_append_v2_disabled',
            'assistant_publish_note_type_required', 'assistant_publish_ref_required',
            'assistant_publish_ref_not_found', 'assistant_publish_ref_kind_not_allowed',
            'assistant_publish_duplicate_text', 'assistant_publish_desk_dispatch',
            'assistant_publish_reason_required', 'assistant_publish_repeat',
            'assistant_publish_tags_required', 'assistant_publish_tags_invalid', 'assistant_publish_none_reason_required',
            'assistant_publish_reply_incomplete', 'assistant_publish_reply_uncovered', 'assistant_publish_reply_tags_conflict',
            'assistant_publish_reply_set_unknown', 'assistant_publish_classification_required',
            'assistant_owed_publication_invalid', 'assistant_publish_owes_required') else 'publish_failed'
        if code in ('dashboard_link_invalid', 'dashboard_link_png_required'):
            # The daemon's own plain refusal for a link, including an older daemon's.
            safe = code
        if isinstance(code, str) and code.startswith('chat_video_'):
            return _refused('assistant.publish.error', response, upload_id=upload_id)
        result = {'type': 'assistant.publish.error', 'error_code': safe, 'upload_id': upload_id}
        if safe == code and code in ('dashboard_link_invalid', 'dashboard_link_png_required') \
                and isinstance(response.get('error'), str):
            result['error'] = response['error'][:200]
        if safe == 'assistant_publish_tags_required':
            result['error'] = ('Use an enabled --tag goal:<id>, lane:<id>, thread:<id>, management, idea, issue, '
                               'general_question or --tag none --none-reason <reason>.')
        if safe in ('assistant_publish_reply_incomplete', 'assistant_publish_reply_uncovered',
                    'assistant_publish_reply_tags_conflict', 'assistant_publish_reply_set_unknown',
                    'assistant_publish_classification_required') and correlation.get('dispatch_id'):
            result['recovery_command'] = shlex.join(['agent-orch', 'assistant', 'pending-replies',
                                                    '--dispatch-id', correlation['dispatch_id']])
        if code in ('assistant_publish_duplicate_text', 'assistant_publish_repeat') and isinstance(response.get('error'), str):
            prefix, _, event_id = response['error'].partition(':')
            if prefix == code and event_id.isdecimal():
                result['previous_event_id'] = int(event_id)
        _print(result)
        return 1
    except AttachmentError as exc:
        _print({'type': 'send_file.error', 'error_code': exc.code,
                **({'error': _SENTENCES[exc.code]} if exc.code in _SENTENCES else {})})
        return 2
    except (OSError, UnicodeError, ValueError):
        _print({'type': 'send_file.error', 'error_code': 'file_or_receipt_invalid'})
        return 2
    except ServiceCredentialUnavailable:
        raise
    except Exception:
        # Transport exceptions can contain credentials, URLs or request payloads.
        _print({'type': 'send_file.error', 'error_code': 'transport_error'})
        return 1
