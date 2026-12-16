"""
Private API endpoint to delete retired learners' S3 certificate files and mark
the corresponding GeneratedCertificate records as deleted.

This view is intentionally kept in edx-arch-experiments (not upstreamed to
openedx/edx-platform) because it is specific to edx's retirement pipeline
infrastructure (S3 bucket layout, retired username pattern, AWS Secrets Manager
secret structure).

Endpoint: POST /api/certificates/v1/retire_certs_s3
"""

import logging
from urllib.parse import urlparse

import backoff
import boto3
from botocore.exceptions import ClientError
from django.db.models import Q
from lms.djangoapps.certificates.data import CertificateStatuses  # pylint: disable=import-error
from lms.djangoapps.certificates.models import GeneratedCertificate  # pylint: disable=import-error
from openedx.core.djangoapps.user_api.accounts.permissions import CanRetireUser  # pylint: disable=import-error
from openedx.core.djangoapps.user_api.models import UserRetirementStatus  # pylint: disable=import-error
from rest_framework import permissions, status
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView

log = logging.getLogger(__name__)

MAX_S3_ATTEMPTS = 5
_EXPECTED_S3_HOST = 's3.amazonaws.com'
_RETIRED_USERNAME_PREFIX = 'retired__user_'


_S3_DELETE_BATCH_SIZE = 1000

# Outcomes of _retire_single_cert.
CERT_RETIRED = 'retired'
CERT_BAD_URL = 'bad_url'
CERT_S3_ERROR = 'error'

# S3 error codes that will never succeed on retry (permission/configuration problems).
_NON_RETRYABLE_S3_ERROR_CODES = frozenset({
    'AccessDenied',
    'AllAccessDisabled',
    'InvalidAccessKeyId',
    'NoSuchBucket',
    'SignatureDoesNotMatch',
})


def _is_non_retryable_s3_error(exc):
    """Return True if retrying the S3 call cannot help (used as backoff ``giveup``)."""
    return exc.response.get('Error', {}).get('Code') in _NON_RETRYABLE_S3_ERROR_CODES


class S3Client:
    """Thin wrapper around boto3 S3 client with exponential backoff."""

    def __init__(self):
        self.client = boto3.client('s3')

    @backoff.on_exception(
        backoff.expo, ClientError, max_tries=MAX_S3_ATTEMPTS, giveup=_is_non_retryable_s3_error,
    )
    def delete_object(self, bucket, key):
        return self.client.delete_object(Bucket=bucket, Key=key)

    @backoff.on_exception(
        backoff.expo, ClientError, max_tries=MAX_S3_ATTEMPTS, giveup=_is_non_retryable_s3_error,
    )
    def _delete_objects_batch(self, bucket, keys):
        """Delete up to 1000 keys in a single S3 DeleteObjects call."""
        response = self.client.delete_objects(
            Bucket=bucket,
            Delete={'Objects': [{'Key': k} for k in keys], 'Quiet': True},
        )
        errors = response.get('Errors', [])
        if errors:
            raise ClientError(
                {'Error': {'Code': errors[0]['Code'], 'Message': errors[0]['Message']}},
                'DeleteObjects',
            )

    def delete_objects_by_prefix(self, bucket, prefix):
        """List all keys under prefix and delete them in batches of 1000."""
        paginator = self.client.get_paginator('list_objects_v2')
        batch = []
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            for obj in page.get('Contents', []):
                batch.append(obj['Key'])
                if len(batch) == _S3_DELETE_BATCH_SIZE:
                    self._delete_objects_batch(bucket, batch)
                    batch = []
        if batch:
            self._delete_objects_batch(bucket, batch)


def _get_user_id_for_retirement(username):
    """
    Return the user_id of the learner being retired, or None.

    ``username`` may be the learner's original or retired username. Returns
    None unless exactly one learner matches.

    tubular sends ``learner['user']['username']``, which it reads once at the
    start of the run. That is normally the *original* username, even though
    RETIRING_LMS has already renamed ``auth_user.username`` to
    ``retired__user_...`` by the time the certificate step runs. On a resumed
    run it can be the retired username instead. UserRetirementStatus records
    both.
    """
    candidates = UserRetirementStatus.objects.filter(
        Q(original_username=username) | Q(retired_username=username)
    )
    # MySQL collation is case-insensitive, so compare exactly in Python (same
    # approach as UserRetirementStatus.get_retirement_for_retirement_action).
    user_ids = {
        r.user_id for r in candidates
        if username in (r.original_username, r.retired_username)
    }
    return user_ids.pop() if len(user_ids) == 1 else None


def _fetch_certs_to_delete_for_user(user_id):
    """
    Returns a queryset of the given learner's GeneratedCertificate records that
    still have a downloadable PDF certificate URL.
    """
    return GeneratedCertificate.objects.filter(
        user_id=user_id,
        download_url__icontains='https://',
        status=CertificateStatuses.downloadable,
    ).order_by('course_id')


def _fetch_certs_to_delete():
    """
    Returns a queryset of GeneratedCertificate records belonging to retired
    users that still have a downloadable PDF certificate URL.

    Matches usernames starting with 'retired__user_' (the prefix applied by the
    retirement pipeline), combined with a downloadable status and an HTTPS URL.
    """
    return GeneratedCertificate.objects.filter(
        user__username__startswith=_RETIRED_USERNAME_PREFIX,
        download_url__icontains='https://',
        status=CertificateStatuses.downloadable,
    ).select_related('user').order_by('user_id', 'course_id')


def _s3_keys_from_cert(cert):
    """
    Derives S3 bucket name, verify prefix, and download key from a certificate.

    Only path-style S3 URLs are accepted:
        https://s3.amazonaws.com/<bucket>/<key>

    Raises ValueError for any other host (virtual-hosted style, CDN, etc.) to
    prevent accidental deletions against an unintended bucket.

    Returns (bucket, verify_prefix, download_key).
    """
    parsed = urlparse(cert.download_url)
    if parsed.netloc != _EXPECTED_S3_HOST:
        raise ValueError(
            f'Unexpected S3 host {parsed.netloc!r} in download_url {cert.download_url!r}; '
            f'expected {_EXPECTED_S3_HOST!r} (path-style URLs only).'
        )
    parts = parsed.path.lstrip('/').split('/', 1)
    if not parts or not parts[0]:
        raise ValueError(f'Cannot derive S3 bucket from download_url: {cert.download_url!r}')
    bucket = parts[0]
    verify_prefix = f'cert/{cert.verify_uuid}/'
    download_key = f'downloads/{cert.download_uuid}/Certificate.pdf'
    return bucket, verify_prefix, download_key


def _retire_single_cert(s3, cert, log_prefix):
    """
    Delete S3 objects for a single certificate and mark it as deleted in the DB.

    Returns one of:
        CERT_RETIRED   S3 objects deleted and DB row marked deleted.
        CERT_BAD_URL   download_url is not a path-style S3 URL; nothing done.
        CERT_S3_ERROR  S3 (or other unexpected) error; DB row left unchanged.
    Failures are logged here.
    """
    try:
        bucket, verify_prefix, download_key = _s3_keys_from_cert(cert)
    except ValueError as exc:
        log.error(
            '%s: skipping cert %s (user %s) — bad download_url: %s',
            log_prefix, cert.id, cert.user_id, exc,
        )
        return CERT_BAD_URL

    try:
        s3.delete_objects_by_prefix(bucket, verify_prefix)
        s3.delete_object(bucket, download_key)

        cert.status = CertificateStatuses.deleted
        cert.download_url = ''
        cert.download_uuid = ''
        cert.save(update_fields=['status', 'download_url', 'download_uuid'])

        log.info(
            '%s: cert %s (user %s) deleted from S3 and marked deleted in DB',
            log_prefix, cert.id, cert.user_id,
        )
        return CERT_RETIRED

    except ClientError as exc:
        log.error('%s: S3 error for cert %s (user %s): %s', log_prefix, cert.id, cert.user_id, exc)
        return CERT_S3_ERROR
    except Exception as exc:  # pylint: disable=broad-except
        log.exception('%s: unexpected error for cert %s (user %s): %s', log_prefix, cert.id, cert.user_id, exc)
        return CERT_S3_ERROR


class RetireCertificatesS3ForUserView(APIView):
    """
    POST /api/certificates/v1/retire_certs_s3_for_user

    Finds the GeneratedCertificate records of the single learner being retired
    that still have a downloadable PDF URL, deletes the corresponding S3
    objects, then marks the DB records as deleted.

    This endpoint is designed to be called per-user as a step in the
    retirement pipeline (``retire_one_learner.py``), unlike
    ``RetireCertificatesS3View`` which processes all pending users in one batch.

    Request body (JSON):
        username (str): the learner's original username or their retired
            username (``retired__user_...``). The learner is resolved through
            their UserRetirementStatus record.

    Auth: requires a JWT/OAuth token for a user with the
    ``accounts.can_retire_user`` permission.

    Responses:
        200  No S3 failures. Certificates with an unrecognised download_url
             are listed in ``skipped`` and logged for manual cleanup.
             Body: {"processed": <int>, "failed": [], "skipped": [<cert_id>, ...]}
        400  Missing or empty ``username`` in request body.
        404  No unique retirement record matches ``username``.
        500  At least one certificate failed S3 deletion (the pipeline must not
             advance this learner), or the database query failed.
             Body on S3 failure: {"processed": <int>, "failed": [<cert_id>, ...], "skipped": [...]}

    The username is deliberately not echoed in the response or logs: tubular
    stores the response text on the retirement record.
    """

    permission_classes = (permissions.IsAuthenticated, CanRetireUser)
    parser_classes = (JSONParser,)

    def post(self, request):
        """
        Delete S3 certificate files for a single retiring learner and mark the
        corresponding GeneratedCertificate records as deleted in the database.
        """
        username = request.data.get('username', '').strip()
        if not username:
            return Response(
                {'error': 'username is required in the request body.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            user_id = _get_user_id_for_retirement(username)
            if user_id is None:
                log.error('retire_certs_s3_for_user: no unique retirement record matches the requested username')
                return Response(
                    {'error': 'No retirement record found for this username.'},
                    status=status.HTTP_404_NOT_FOUND,
                )
            certs = list(_fetch_certs_to_delete_for_user(user_id))
        except Exception as exc:  # pylint: disable=broad-except
            log.exception('retire_certs_s3_for_user: failed to query certificates: %s', exc)
            return Response(
                {'error': 'Failed to query certificates from database.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        log.info('retire_certs_s3_for_user: processing %d certificate(s) for user_id %s', len(certs), user_id)

        s3 = S3Client()
        processed = 0
        failed_ids = []
        skipped_ids = []

        for cert in certs:
            result = _retire_single_cert(s3, cert, 'retire_certs_s3_for_user')
            if result == CERT_RETIRED:
                processed += 1
            elif result == CERT_BAD_URL:
                skipped_ids.append(cert.id)
            else:
                failed_ids.append(cert.id)

        response_data = {'processed': processed, 'failed': failed_ids, 'skipped': skipped_ids}

        if failed_ids:
            # 5xx so tubular retries and then marks the learner ERRORED rather
            # than advancing to CERTIFICATES_COMPLETE.
            log.error(
                'retire_certs_s3_for_user: user_id %s: %d certificate(s) failed S3 deletion: cert_ids=%s',
                user_id, len(failed_ids), failed_ids,
            )
            return Response(response_data, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        if skipped_ids:
            # A bad URL can never succeed on retry, so don't block the learner;
            # log at ERROR so it is picked up for manual cleanup.
            log.error(
                'retire_certs_s3_for_user: user_id %s: %d certificate(s) have an unrecognised download_url '
                'and need manual cleanup: cert_ids=%s',
                user_id, len(skipped_ids), skipped_ids,
            )

        log.info('retire_certs_s3_for_user: user_id %s: %d certificate(s) retired', user_id, processed)
        return Response(response_data, status=status.HTTP_200_OK)


class RetireCertificatesS3View(APIView):
    """
    POST /api/certificates/v1/retire_certs_s3

    Finds all GeneratedCertificate records for retired users that still have a
    downloadable PDF URL, deletes the corresponding S3 objects, then marks the
    DB record as deleted.

    The S3 delete always happens before the DB update (per certificate). If S3
    fails the DB is left unchanged, so the certificate stays in the query and
    will be retried on the next invocation. S3 delete is idempotent for
    already-deleted objects, making retries safe.

    Query parameters:
        dry_run (bool, default false): when true, logs actions but makes no
            changes to S3 or the database.
        batch_size (int, default 0): when non-zero, limits the number of
            certificates processed in a single call. Use with a scheduled job
            to drain the queue incrementally.

    Auth: requires a JWT/OAuth token for a user with the
    ``accounts.can_retire_user`` permission (same permission used by all other
    retirement endpoints).

    Responses:
        200  All certificates processed successfully.
             Body: {"processed": <int>, "failed": []}
        207  Partial success — some certificates failed S3 deletion.
             Body: {"processed": <int>, "failed": [<cert_id>, ...]}
        500  Unexpected error before any processing began.
    """

    permission_classes = (permissions.IsAuthenticated, CanRetireUser)
    parser_classes = (JSONParser,)

    def post(self, request):
        """
        Delete S3 certificate files for retired learners and mark the
        corresponding GeneratedCertificate records as deleted in the database.
        """
        dry_run = request.query_params.get('dry_run', 'false').lower() == 'true'
        try:
            batch_size = int(request.query_params.get('batch_size', 0))
        except (ValueError, TypeError):
            batch_size = 0
        if batch_size < 0:
            return Response(
                {'error': 'batch_size must be a non-negative integer (0 = no limit).'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        s3 = S3Client()

        try:
            certs = _fetch_certs_to_delete()
            if batch_size > 0:
                certs = certs[:batch_size]
            certs = certs.iterator(chunk_size=100)
        except Exception as exc:  # pylint: disable=broad-except
            log.exception('retire_certs_s3: failed to query certificates: %s', exc)
            return Response(
                {'error': 'Failed to query certificates from database.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        log.info(
            'retire_certs_s3: starting certificate retirement (dry_run=%s, batch_size=%s)',
            dry_run, batch_size or 'unlimited',
        )

        processed = 0
        failed_ids = []

        for cert in certs:
            if dry_run:
                try:
                    bucket, verify_prefix, download_key = _s3_keys_from_cert(cert)
                    log.info(
                        '[dry_run] Would delete s3://%s/%s* and s3://%s/%s for cert_id=%s user_id=%s',
                        bucket, verify_prefix, bucket, download_key, cert.id, cert.user_id,
                    )
                    processed += 1
                except ValueError as exc:
                    log.error('[dry_run] cert_id=%s user_id=%s would fail: %s', cert.id, cert.user_id, exc)
                    failed_ids.append(cert.id)
                continue

            if _retire_single_cert(s3, cert, 'retire_certs_s3') == CERT_RETIRED:
                processed += 1
            else:
                failed_ids.append(cert.id)

        response_data = {'processed': processed, 'failed': failed_ids}

        if failed_ids:
            log.warning(
                'retire_certs_s3: completed %d certificate(s) with %d failure(s): cert_ids=%s',
                processed + len(failed_ids), len(failed_ids), failed_ids,
            )
            return Response(response_data, status=status.HTTP_207_MULTI_STATUS)

        log.info('retire_certs_s3: completed %d certificate(s) successfully', processed)
        return Response(response_data, status=status.HTTP_200_OK)
