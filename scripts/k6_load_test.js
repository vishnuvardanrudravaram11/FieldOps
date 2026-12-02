import http from 'k6/http';
import { check, group, sleep } from 'k6';

export const options = {
  stages: [
    { duration: '5s', target: 10 },
    { duration: '15s', target: 20 },
    { duration: '5s', target: 0 },
  ],
  thresholds: {
    http_req_failed: ['rate<0.01'],
    http_req_duration: ['p(95)<500'],
  },
};

const BASE_URL = __ENV.BASE_URL || 'http://127.0.0.1:18080';
const LOGIN_EMAIL = __ENV.K6_EMAIL || 'owner@demo.local';
const LOGIN_PASSWORD = __ENV.K6_PASSWORD || 'FieldOps-Dev-2026!';
const ORG_SLUG = __ENV.K6_ORG || 'demo-organization';

export function setup() {
  const loginRes = http.post(
    `${BASE_URL}/api/v1/auth/token/`,
    JSON.stringify({ email: LOGIN_EMAIL, password: LOGIN_PASSWORD }),
    { headers: { 'Content-Type': 'application/json' } }
  );

  check(loginRes, {
    'setup login succeeded': (r) => r.status === 200,
    'access token present': (r) => Boolean(r.json('access')),
  });

  return {
    token: loginRes.json('access') || '',
    orgSlug: ORG_SLUG,
  };
}

export default function (data) {
  const headers = {
    Authorization: `Bearer ${data.token}`,
    'X-Organization': data.orgSlug,
  };

  group('health', () => {
    const res = http.get(`${BASE_URL}/health/live/`);
    check(res, { 'health 200': (r) => r.status === 200 });
  });

  group('core_api_reads', () => {
    const endpoints = [
      '/api/v1/assets/?page_size=25',
      '/api/v1/work-orders/?page_size=25',
      '/api/v1/service-requests/?page_size=25',
      '/api/v1/dashboards/operations/',
      '/api/v1/stock-balances/?page_size=25',
      '/api/v1/coverage-agreements/?page_size=25',
    ];
    for (const path of endpoints) {
      const res = http.get(`${BASE_URL}${path}`, { headers });
      check(res, {
        [`${path} 200`]: (r) => r.status === 200,
      });
    }
  });

  sleep(0.2);
}
