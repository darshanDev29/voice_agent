// Set PUBLIC_API_BASE_URL (server-side) to the address partners should call, e.g.
// https://followup.example.com. The API is served under /api on the same host.
const HOST = (process.env.PUBLIC_API_BASE_URL ?? "https://YOUR-HOST").replace(
  /\/$/,
  "",
);
const BASE = `${HOST}/api`;

const TOKEN_REQUEST = `curl -X POST ${BASE}/auth/token \\
  -H "Content-Type: application/json" \\
  -d '{"client_id": "vac_xxxxxxxx", "client_secret": "YOUR_SECRET"}'`;

const TOKEN_RESPONSE = `{
  "access_token": "eyJ...",
  "token_type": "bearer",
  "expires_in": 900,
  "scope": "customers:import customers:read"
}`;

const IMPORT_REQUEST = `curl -X POST ${BASE}/customers/import \\
  -H "Authorization: Bearer ACCESS_TOKEN" \\
  -H "Content-Type: application/json" \\
  -d '{
    "customers": [
      {
        "customer_id": "CUST-1001",
        "customer_name": "Asha Verma",
        "phone_number": "+91 98765 43210",
        "preferred_language": "Hindi",
        "invoice_number": "INV-5001",
        "amount_due": 12500.50,
        "due_date": "2026-11-15",
        "payment_status": "overdue"
      }
    ]
  }'`;

const IMPORT_RESPONSE = `{
  "total": 1,
  "clients_created": 1,
  "calls_queued": 0,
  "results": [
    {
      "customer_id": "CUST-1001",
      "client_id": "7b0c1c58-3d1e-4a52-9a0e-3c1d9f2b6a10",
      "invoice_number": "INV-5001",
      "client_created": true,
      "task_queued": false
    }
  ]
}`;

const READ_REQUEST = `curl "${BASE}/customers/imports?limit=50&offset=0" \\
  -H "Authorization: Bearer ACCESS_TOKEN"`;

const PYTHON = `import requests

BASE = "${BASE}"

# 1. Exchange your credentials for a token (valid 15 minutes).
token = requests.post(
    f"{BASE}/auth/token",
    json={"client_id": "vac_xxxxxxxx", "client_secret": "YOUR_SECRET"},
    timeout=15,
).json()["access_token"]

# 2. Send customers.
res = requests.post(
    f"{BASE}/customers/import",
    headers={"Authorization": f"Bearer {token}"},
    json={
        "customers": [
            {
                "customer_id": "CUST-1001",
                "customer_name": "Asha Verma",
                "phone_number": "+91 98765 43210",
                "invoice_number": "INV-5001",
                "amount_due": 12500.50,
                "due_date": "2026-11-15",
                "payment_status": "overdue",
            }
        ]
    },
    timeout=30,
)
res.raise_for_status()
print(res.json())`;

const NODE = `const BASE = "${BASE}";

// 1. Exchange your credentials for a token (valid 15 minutes).
const auth = await fetch(\`\${BASE}/auth/token\`, {
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify({ client_id: "vac_xxxxxxxx", client_secret: "YOUR_SECRET" }),
});
if (!auth.ok) throw new Error(\`Sign-in failed: \${auth.status}\`);
const { access_token } = await auth.json();

// 2. Send customers.
const res = await fetch(\`\${BASE}/customers/import\`, {
  method: "POST",
  headers: {
    Authorization: \`Bearer \${access_token}\`,
    "Content-Type": "application/json",
  },
  body: JSON.stringify({
    customers: [
      {
        customer_id: "CUST-1001",
        customer_name: "Asha Verma",
        phone_number: "+91 98765 43210",
        invoice_number: "INV-5001",
        amount_due: 12500.5,
        due_date: "2026-11-15",
        payment_status: "overdue",
      },
    ],
  }),
});
console.log(await res.json());`;

const VALIDATION_ERROR = `{
  "detail": [
    {
      "type": "extra_forbidden",
      "loc": ["body", "customers", 0, "organization_id"],
      "msg": "Extra inputs are not permitted"
    }
  ]
}`;

const FIELDS: [string, string, string, string][] = [
  [
    "customer_id",
    "string",
    "Yes",
    "Your own ID for the customer. Letters, digits, - and _ only, 1–64 characters.",
  ],
  [
    "customer_name",
    "string",
    "Yes",
    "Full name, up to 120 characters, with at least one letter. No line breaks or control characters, and none of < > { } ` \\.",
  ],
  [
    "phone_number",
    "string",
    "Yes",
    "Contact number with 7–15 digits, ideally in international format (+91 98765 43210). Digits, spaces, ( ) . - and an optional leading + only.",
  ],
  [
    "preferred_language",
    "string",
    "No",
    "For example Hindi, English or en-IN: letters, spaces, - and parentheses, up to 50 characters. Omit if unknown.",
  ],
  [
    "invoice_number",
    "string",
    "Yes",
    "Your invoice reference, up to 100 characters: letters, digits, spaces and / _ . # -, starting with a letter or digit.",
  ],
  [
    "amount_due",
    "number",
    "Yes",
    "Amount still owed. Greater than 0 and at most 999,999,999,999.99.",
  ],
  ["due_date", "string", "Yes", "Invoice due date as YYYY-MM-DD, between 2000 and 2100."],
  [
    "payment_status",
    "string",
    "Yes",
    "One of unpaid, partially_paid, overdue.",
  ],
];

const STATUSES: [string, string, string][] = [
  ["200", "OK", "Customers were saved. See the response body."],
  [
    "401",
    "Unauthorized",
    "Missing, expired or invalid token, or the client was disabled. Request a new token.",
  ],
  [
    "403",
    "Forbidden",
    "Your client does not have the customers:import (or customers:read) permission.",
  ],
  [
    "422",
    "Unprocessable",
    "A field is missing or invalid, or the body has a field that is not allowed. The response says which one.",
  ],
  [
    "429",
    "Too many requests",
    "You are sending too fast. Wait for the number of seconds in the Retry-After header.",
  ],
  [
    "503",
    "Unavailable",
    "The service is temporarily unable to save data. Retry shortly.",
  ],
];

function Code({ children, label }: { children: string; label?: string }) {
  return (
    <figure className="docs-code">
      {label && <figcaption>{label}</figcaption>}
      <pre tabIndex={0}>
        <code>{children}</code>
      </pre>
    </figure>
  );
}

export function CustomerImportDocs({
  standalone = false,
}: {
  standalone?: boolean;
}) {
  return (
    <div className="docs">
      {standalone && (
        <header className="docs-header">
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img
            src="/brand/exigo-logo.svg"
            alt="Exigo Tech"
            className="docs-logo"
          />
          <p className="eyebrow">Developer documentation</p>
          <h1>Customer Import API</h1>
          <p className="muted">
            Send your customers and their pending invoices to the Payment
            Follow-up Agent. Your data is stored under your organization and is
            visible only to you and to our team.
          </p>
        </header>
      )}

      <nav className="docs-toc card" aria-label="On this page">
        <a href="#quickstart">Quick start</a>
        <a href="#authentication">Authentication</a>
        <a href="#import">Import customers</a>
        <a href="#read">List your imports</a>
        <a href="#errors">Errors and limits</a>
        <a href="#examples">Code examples</a>
      </nav>

      <section id="quickstart" className="card docs-section">
        <h2>Quick start</h2>
        <ol>
          <li>
            Ask us to create an <strong>API client</strong> for your
            organization. You receive a <code>client_id</code> and a{" "}
            <code>client_secret</code>. The secret is shown once, so store it
            safely.
          </li>
          <li>
            Call <code>POST /auth/token</code> with them to get an access token
            (valid 15 minutes).
          </li>
          <li>
            Call <code>POST /customers/import</code> with that token to send
            customers.
          </li>
        </ol>
        <p>
          Base URL: <code>{BASE}</code>. All requests and responses use JSON
          over HTTPS.
        </p>
      </section>

      <section id="authentication" className="card docs-section">
        <h2>Authentication</h2>
        <p>
          Exchange your client credentials for a short-lived token, then send it
          as a Bearer token on every request.
        </p>
        <p className="docs-endpoint">
          <span className="docs-method">POST</span> <code>/auth/token</code>
        </p>
        <Code label="Request">{TOKEN_REQUEST}</Code>
        <Code label="Response 200">{TOKEN_RESPONSE}</Code>
        <p>
          Send the token on later requests:{" "}
          <code>Authorization: Bearer ACCESS_TOKEN</code>. When it expires (
          <code>expires_in</code> seconds, currently 900) request a new one.
        </p>
        <ul>
          <li>
            Your organization is taken from the token. You never send it in the
            request.
          </li>
          <li>
            Keep the secret on your server. Never put it in a browser, mobile
            app or public repository. If it leaks, tell us and we will rotate
            it.
          </li>
          <li>Repeated wrong credentials are rate limited (HTTP 429).</li>
        </ul>
      </section>

      <section id="import" className="card docs-section">
        <h2>Import customers</h2>
        <p className="docs-endpoint">
          <span className="docs-method">POST</span>{" "}
          <code>/customers/import</code>
        </p>
        <p>
          Saves customers together with one pending invoice each. Requires the{" "}
          <code>customers:import</code> permission. Send between 1 and 500
          customers per request.
        </p>
        <h3>Customer fields</h3>
        <div className="docs-table-wrap">
          <table className="table">
            <thead>
              <tr>
                <th>Field</th>
                <th>Type</th>
                <th>Required</th>
                <th>Description</th>
              </tr>
            </thead>
            <tbody>
              {FIELDS.map(([name, type, required, text]) => (
                <tr key={name}>
                  <td>
                    <code>{name}</code>
                  </td>
                  <td>{type}</td>
                  <td>{required}</td>
                  <td>{text}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <p className="muted small">
          Fields that are not listed above are rejected with a 422, including{" "}
          <code>organization_id</code>.
        </p>
        <Code label="Request">{IMPORT_REQUEST}</Code>
        <Code label="Response 200">{IMPORT_RESPONSE}</Code>
        <h3>Response fields</h3>
        <ul>
          <li>
            <code>total</code>: number of customers processed.
          </li>
          <li>
            <code>clients_created</code>: how many were new to us. The rest were
            updated.
          </li>
          <li>
            <code>results[].client_id</code>: our internal ID for the customer.
          </li>
          <li>
            <code>calls_queued</code> and <code>task_queued</code> are
            informational and can be ignored by integrations.
          </li>
        </ul>
        <h3>Sending the same data again</h3>
        <p>
          Importing is safe to repeat. Sending an existing{" "}
          <code>customer_id</code> updates that customer, and sending an
          existing <code>invoice_number</code> updates that invoice, so you can
          retry after a timeout without creating duplicates. If a customer has
          paid, send the next sync with the updated amount and status.
        </p>
      </section>

      <section id="read" className="card docs-section">
        <h2>List your imports</h2>
        <p className="docs-endpoint">
          <span className="docs-method docs-method-get">GET</span>{" "}
          <code>/customers/imports</code>
        </p>
        <p>
          Returns what you have imported, newest first, with who sent it and
          when. Requires the <code>customers:read</code> permission and only
          ever returns your own organization.
        </p>
        <ul>
          <li>
            <code>limit</code>: 1–200 (default 50)
          </li>
          <li>
            <code>offset</code>: how many rows to skip (default 0)
          </li>
        </ul>
        <Code label="Request">{READ_REQUEST}</Code>
      </section>

      <section id="errors" className="card docs-section">
        <h2>Errors and limits</h2>
        <div className="docs-table-wrap">
          <table className="table">
            <thead>
              <tr>
                <th>Status</th>
                <th>Meaning</th>
                <th>What to do</th>
              </tr>
            </thead>
            <tbody>
              {STATUSES.map(([code, name, text]) => (
                <tr key={code}>
                  <td>
                    <code>{code}</code>
                  </td>
                  <td>{name}</td>
                  <td>{text}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <p>Validation errors (422) point at the exact field:</p>
        <Code label="Response 422">{VALIDATION_ERROR}</Code>
        <h3>Limits</h3>
        <ul>
          <li>Up to 500 customers per import request.</li>
          <li>Up to 60 import requests per minute per client.</li>
          <li>Access tokens last 15 minutes.</li>
        </ul>
      </section>

      <section id="examples" className="card docs-section">
        <h2>Code examples</h2>
        <Code label="Python">{PYTHON}</Code>
        <Code label="Node.js 18+">{NODE}</Code>
      </section>

      <footer className="docs-footer muted small">
        Need credentials, a higher limit or help? Contact your Exigo Tech
        representative.
      </footer>
    </div>
  );
}
