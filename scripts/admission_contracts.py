"""Exercise rendered policies and signer RBAC in server-dry-run's kind cluster."""

import json

import yaml

NAMESPACE = 'admission-contracts'
CERT_MANAGER = ('cert-manager', 'cert-manager')
STAGING = {'kind': 'ClusterIssuer', 'name': 'letsencrypt-staging'}


def resource(api, kind, spec, *, namespace=NAMESPACE, name='contract'):
    return {
        'apiVersion': api,
        'kind': kind,
        'metadata': {'namespace': namespace, 'name': name},
        'spec': spec,
    }


class Contracts:
    def __init__(self, cluster):
        self.cluster = cluster
        self.problems = []

    def request(self, label, args, *, manifest=None, controller=False, expected=None):
        outcome, policy, value = expected or (None, None, None)
        if outcome == 'labels':
            args = [*args, '-o', 'jsonpath={.metadata.labels}']
        result = self.cluster.run(
            args,
            stdin=yaml.safe_dump(manifest) if manifest else None,
            impersonate=not controller,
            service_account=CERT_MANAGER if controller else None,
        )
        passed = result.returncode == 0
        description = f'{outcome} from {policy}' if expected else 'admission'
        if outcome == 'labels':
            passed = passed and json.loads(result.stdout or '{}') == value
        elif outcome == 'deny':
            passed = (
                result.returncode != 0
                and f"ValidatingAdmissionPolicy '{policy}'" in result.stderr
                and f'denied request: {value}' in result.stderr
            )
        elif expected:
            prefix = f"Warning: Validation failed for ValidatingAdmissionPolicy '{policy}'"
            warnings = [line for line in result.stderr.splitlines() if line.startswith(prefix)]
            if outcome == 'warn':
                passed = passed and any(value in line for line in warnings)
            else:
                passed = passed and not warnings
        if not passed:
            detail = result.stderr.strip() or (result.stdout if outcome == 'labels' else 'admitted')
            self.problems.append(f'{label}: expected {description}; {detail}')
        print(f'{label}: {"pass" if passed else "fail"}')
        return passed

    def create(self, label, obj, *, persist=False, **expectation):
        args = ['create', '-f', '-']
        if not persist:
            args.append('--dry-run=server')
        return self.request(label, args, manifest=obj, **expectation)

    def patch(self, label, kind, body, *, name='contract', **expectation):
        args = [
            'patch',
            kind,
            name,
            '-n',
            NAMESPACE,
            '--type=merge',
            '--dry-run=server',
            '-p',
            json.dumps(body),
        ]
        self.request(label, args, **expectation)


def issuer_contracts(check):
    api = 'cert-manager.io/v1'
    check.create(
        'namespaced self-signed issuer',
        resource(api, 'Issuer', {'selfSigned': {}}, name='local'),
    )
    check.create(
        'self-signed webhook Certificate',
        resource(
            api,
            'Certificate',
            {
                'secretName': 'local-tls',
                'issuerRef': {'name': 'local'},
                'dnsNames': [f'webhook.{NAMESPACE}.svc'],
            },
        ),
    )
    spec = {'secretName': 'staging-tls', 'issuerRef': STAGING, 'dnsNames': ['*.k8s.wlkr.ch']}
    certificate = resource(api, 'Certificate', spec, namespace='kube-system')
    check.create('gateway staging Certificate', certificate)
    check.create(
        'staging Certificate from a workload namespace',
        resource(api, 'Certificate', spec),
        expected=(
            'deny',
            'certificate-issuer-scope',
            'A ClusterIssuer certificate comes from kube-system',
        ),
    )


def startup_contracts(check):
    # Only run in the disposable cluster: the negative case attempts a real create.
    probe = resource(
        'cert-manager.io/v1',
        'CertificateRequest',
        {'request': 'Y29udHJhY3Q=', 'issuerRef': {'name': 'probe'}},
        namespace='cert-manager',
        name='cmapichecker-valid-contract',
    )
    for dry_run in (True, False):
        args = ['create', '-f', '-']
        if dry_run:
            args.append('--dry-run=server')
        result = check.cluster.run(
            args,
            stdin=yaml.safe_dump(probe),
            service_account=('cert-manager', 'cert-manager-startupapicheck'),
        )
        passed = (
            result.returncode == 0
            if dry_run
            else (
                result.returncode != 0
                and "ValidatingAdmissionPolicy 'certificate-request-scope'" in result.stderr
                and 'denied request' in result.stderr
            )
        )
        label = f'startup API check dry-run={dry_run}'
        if not passed:
            check.problems.append(f'{label}: {result.stderr or "unexpected admission"}')
        print(f'{label}: {"pass" if passed else "fail"}')


def issuance_contracts(check):
    # The API server validates the CRD shape; the cert-manager webhook/controller
    # is not installed in this suite, so the CSR field only needs to be base64.
    request = {'request': 'Y29udHJhY3Q=', 'issuerRef': STAGING}
    acme = 'acme.cert-manager.io/v1'
    url = 'https://acme.invalid'
    challenge = {
        'issuerRef': STAGING,
        'authorizationURL': f'{url}/authz/1',
        'url': f'{url}/challenge/1',
        'dnsName': 'k8s.wlkr.ch',
        'type': 'DNS-01',
        'solver': {'dns01': {'route53': {}}},
        'token': 'fixture-token',
        'key': 'fixture-key',
    }
    intermediates = [
        (
            resource('cert-manager.io/v1', 'CertificateRequest', request),
            'certificaterequests.cert-manager.io',
            {'isCA': True},
        ),
        (
            resource(acme, 'Order', {**request, 'dnsNames': ['k8s.wlkr.ch']}),
            'orders.acme.cert-manager.io',
            {'dnsNames': ['wollbi.ch']},
        ),
        (
            resource(acme, 'Challenge', challenge),
            'challenges.acme.cert-manager.io',
            {'token': 'new-token'},
        ),
    ]
    denied = (
        'deny',
        'certificate-request-scope',
        'Only cert-manager may create or change an issuance request, order or challenge.',
    )
    for obj, kind, change in intermediates:
        label = obj['kind']
        check.create(f'untrusted {label} create', obj, expected=denied)
        if check.create(f'controller {label} create', obj, controller=True, persist=True):
            check.patch(f'controller {label} update', kind, {'spec': change}, controller=True)
            check.patch(f'untrusted {label} spec update', kind, {'spec': change}, expected=denied)
            check.patch(
                f'{label} metadata maintenance',
                kind,
                {
                    'metadata': {'annotations': {'homelab.wlkr.ch/contract': 'maintenance'}},
                },
            )
    check.create(
        'controller renewal CertificateRequest for self-signed Issuer',
        resource(
            'cert-manager.io/v1',
            'CertificateRequest',
            {
                **request,
                'issuerRef': {'name': 'local', 'kind': 'Issuer'},
            },
            name='local-2',
        ),
        controller=True,
    )


def approval_contracts(check):
    # These are the signer name checks made by cert-manager's approval webhook.
    namespace, name = CERT_MANAGER
    cases = [
        ('clusterissuers.cert-manager.io/letsencrypt-prod', True),
        ('clusterissuers.cert-manager.io/letsencrypt-staging', True),
        ('clusterissuers.cert-manager.io/other', False),
        ('clusterissuers.cert-manager.io/*', False),
        ('issuers.cert-manager.io/*', True),
    ]
    for signer, allowed in cases:
        review = {
            'apiVersion': 'authorization.k8s.io/v1',
            'kind': 'SubjectAccessReview',
            'spec': {
                'user': f'system:serviceaccount:{namespace}:{name}',
                'groups': [
                    'system:serviceaccounts',
                    f'system:serviceaccounts:{namespace}',
                    'system:authenticated',
                ],
                'resourceAttributes': {
                    'group': 'cert-manager.io',
                    'resource': 'signers',
                    'verb': 'approve',
                    'name': signer,
                },
            },
        }
        verdict = json.loads(
            check.cluster.must(['create', '-f', '-', '-o', 'json'], yaml.safe_dump(review))
        )['status']
        passed = verdict['allowed'] == allowed and not verdict.get('evaluationError')
        if not passed:
            check.problems.append(f'approve {signer}: expected allowed={allowed}; {verdict}')
        print(f'approve {signer}: {"pass" if passed else "fail"}')


def workload_contracts(check):
    parent = {'namespace': 'kube-system', 'name': 'apps-gateway', 'sectionName': 'https'}
    route = {'parentRefs': [parent], 'hostnames': ['admission-contracts.k8s.wlkr.ch']}
    api = 'gateway.networking.k8s.io/v1'
    policy = 'route-hostnames-reserved'
    check.create('owned workload route and listener', resource(api, 'HTTPRoute', route))
    for host, message in [
        ('*.k8s.wlkr.ch', 'Use explicit names'),
        ('unregistered.infra.k8s.wlkr.ch', 'Use explicit names'),
        ('auth.k8s.wlkr.ch', 'This hostname belongs to another namespace'),
    ]:
        check.create(
            f'route claiming {host}',
            resource(api, 'HTTPRoute', {**route, 'hostnames': [host]}),
            expected=('deny', policy, message),
        )
    check.create(
        'route attached to the wrong listener',
        resource(api, 'HTTPRoute', {**route, 'parentRefs': [{**parent, 'sectionName': 'ssh'}]}),
        expected=('deny', policy, 'Every parent must select the Gateway listener'),
    )

    api = 'monitoring.coreos.com/v1'
    for kind, endpoints, policy in [
        ('ServiceMonitor', 'endpoints', 'monitoring-scrape-boundaries'),
        ('PodMonitor', 'podMetricsEndpoints', 'monitoring-pod-scrape-boundaries'),
    ]:
        spec = {'selector': {'matchLabels': {'app': 'contract'}}, endpoints: [{'port': 'metrics'}]}
        check.create(f'local {kind}', resource(api, kind, spec))
        for label, invalid, message in [
            (
                'cross-namespace',
                {'namespaceSelector': {'any': True}},
                'Workload monitors may only scrape their own namespace.',
            ),
            (
                'proxy',
                {endpoints: [{'port': 'metrics', 'proxyUrl': 'http://proxy.invalid'}]},
                'Workload monitors may not override scrape destinations.',
            ),
            (
                'control-plane class',
                {'scrapeClass': 'kube-prometheus-stack-control-plane'},
                'Workload monitors may not use the control-plane scrape class.',
            ),
        ]:
            check.create(
                f'{kind} {label}',
                resource(api, kind, {**spec, **invalid}),
                expected=('deny', policy, message),
            )


def database_claim_contracts(check, claim):
    # An exemption cannot grant access to another bucket or overwrite a different Secret.
    metadata = {**claim['metadata'], 'annotations': {'homelab.wlkr.ch/backup-exempt': 'fixture'}}
    scope = 'obc-bucket-scope'
    for label, name, spec in (
        ('foreign bucket', 'db-archive', {'bucketName': 'offsite'}),
        ('overlapping namespace', 'db-archive', {'bucketName': f'{NAMESPACE}-other-db'}),
        ('different class', 'db-archive', {'storageClassName': 'other'}),
        ('generated name', 'db-archive', {'generateBucketName': NAMESPACE}),
        ('different claim name', 'other', {}),
    ):
        candidate = {
            **claim,
            'metadata': {**metadata, 'name': name},
            'spec': {**claim['spec'], **spec},
        }
        check.create(label, candidate, expected=('deny', scope, 'Only db-archive may claim'))
    check.create(
        'restore a bound database claim',
        {**claim, 'spec': {**claim['spec'], 'objectBucketName': f'obc-{NAMESPACE}-db-archive'}},
    )
    check.create(
        'preselected foreign ObjectBucket',
        {**claim, 'spec': {**claim['spec'], 'objectBucketName': 'obc-other-db-archive'}},
        expected=('deny', scope, 'A database claim binds only'),
    )


def database_secret_contracts(check):
    """Only empty fixtures in kind. Return just labels from the API server."""
    name = 'db-archive'
    metadata = {'name': name, 'namespace': NAMESPACE}
    owner = {
        'apiVersion': 'objectbucket.io/v1alpha1',
        'kind': 'ObjectBucketClaim',
        'name': name,
        'uid': 'fixture',
    }
    labels = {'bucket-provisioner': 'rook-ceph.ceph.rook.io-bucket'}
    exclude = 'velero.io/exclude-from-backup'
    excluded = ('labels', 'db-archive-secret', {**labels, exclude: 'true'})
    secret = {'apiVersion': 'v1', 'kind': 'Secret'}
    generated = {**metadata, 'labels': labels, 'ownerReferences': [owner]}
    check.create(
        'generated archive Secret',
        {**secret, 'metadata': generated},
        expected=excluded,
    )
    check.create(
        'Loki claim Secret',
        {
            **secret,
            'metadata': {
                **generated,
                'name': 'loki-bucket',
                'ownerReferences': [{**owner, 'name': 'loki-bucket'}],
            },
        },
        expected=('labels', 'db-archive-secret', labels),
    )
    check.create(
        'database application Secret',
        {**secret, 'metadata': {**metadata, 'name': 'database-app'}},
        expected=('labels', 'db-archive-secret', {}),
    )
    if check.create(
        'same name without a claim owner',
        {**secret, 'metadata': metadata},
        expected=('labels', 'db-archive-secret', {}),
        persist=True,
    ):
        check.patch(
            'reconciled archive Secret',
            'secret',
            {'metadata': {'ownerReferences': [owner], 'labels': {**labels, exclude: 'false'}}},
            name=name,
            expected=excluded,
        )


def storage_contracts(check, apps):
    user = resource(
        'ceph.rook.io/v1',
        'CephObjectStoreUser',
        {'store': 'object-store', 'clusterNamespace': 'rook-ceph'},
        name=f'{NAMESPACE}.writer',
    )
    claim = resource(
        'objectbucket.io/v1alpha1',
        'ObjectBucketClaim',
        {'bucketName': f'{NAMESPACE}-db', 'storageClassName': 'ceph-bucket'},
        name='db-archive',
    )
    database_claim_contracts(check, claim)
    database_secret_contracts(check)
    for obj, kind, field, policy, message in [
        (
            user,
            'cephobjectstoreusers.ceph.rook.io',
            'quotas',
            'object-store-quota',
            'An object store user outside rook-ceph sets spec.quotas.maxSize.',
        ),
        (
            claim,
            'objectbucketclaims.objectbucket.io',
            'additionalConfig',
            'object-bucket-quota',
            'An ObjectBucketClaim sets a positive maxSize in additionalConfig.',
        ),
    ]:
        label = obj['kind']
        check.create(f'{label} missing quota', obj, expected=('warn', policy, message))
        obj['spec'][field] = {'maxSize': '1Gi'}
        if check.create(
            f'{label} positive quota', obj, persist=True, expected=('quiet', policy, None)
        ):
            check.patch(
                f'{label} zero quota on update',
                kind,
                {'spec': {field: {'maxSize': '0'}}},
                name=obj['metadata']['name'],
                expected=('warn', policy, message),
            )
            check.patch(
                f'{label} removed quota on update',
                kind,
                {'spec': {field: None}},
                name=obj['metadata']['name'],
                expected=('warn', policy, message),
            )
    bucket = 'objectbucketclaims.objectbucket.io'
    check.patch(
        'provisioner binds the database claim',
        bucket,
        {'spec': {'objectBucketName': f'obc-{NAMESPACE}-db-archive'}},
        name='db-archive',
    )
    check.patch(
        'database claim binding to another ObjectBucket',
        bucket,
        {'spec': {'objectBucketName': 'obc-other-db-archive'}},
        name='db-archive',
        expected=('deny', 'obc-bucket-scope', 'A database claim binds only'),
    )
    check.patch(
        'database claim adding a bucket policy',
        bucket,
        {'spec': {'additionalConfig': {'bucketPolicy': '{}'}}},
        name='db-archive',
        expected=('deny', 'obc-bucket-scope', 'A database claim accepts quota settings only.'),
    )
    offsite = next(
        obj
        for obj in apps['backup']
        if obj['kind'] == 'ObjectBucketClaim' and obj['metadata']['name'] == 'offsite-bucket'
    )
    check.create(
        'shared claim without backup exemption',
        {**offsite, 'metadata': {'namespace': 'backup', 'name': 'offsite-bucket'}},
        expected=('deny', 'obc-backup-exempt', 'A non-database claim carries'),
    )
    # A user-level limit on the real shared claim must not silence its warning.
    config = {**offsite['spec']['additionalConfig'], 'maxSize': '1Gi'}
    check.create(
        'shared offsite claim with an ineffective user quota',
        {**offsite, 'spec': {**offsite['spec'], 'additionalConfig': config}},
        expected=(
            'warn',
            'object-bucket-quota',
            'An explicitly owned bucket needs a measured bucket quota',
        ),
    )


def check_contracts(cluster, apps):
    """Opt-in for full platform renders; used only on fresh disposable kind clusters."""
    rbac = [
        obj
        for obj in apps.get('cert-manager', [])
        if obj['kind'] in {'ClusterRole', 'ClusterRoleBinding'}
        or (
            obj['kind'] in {'Role', 'RoleBinding'}
            and obj['metadata']['name'] == 'cert-manager-startupapicheck:create-cert'
        )
    ]
    if not rbac:
        return ['the full platform render must include cert-manager RBAC']
    problems = cluster.apply(rbac, impersonate=False)
    if problems:
        return problems
    cluster.must(['create', 'namespace', NAMESPACE])
    check = Contracts(cluster)
    issuer_contracts(check)
    startup_contracts(check)
    issuance_contracts(check)
    approval_contracts(check)
    workload_contracts(check)
    storage_contracts(check, apps)
    cluster.must(['delete', 'namespace', NAMESPACE, '--wait=false'])
    return check.problems
