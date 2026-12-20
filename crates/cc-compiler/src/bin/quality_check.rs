//! Quality validation benchmark for AgentQila.
//!
//! Run with: `cargo run -p cc-compiler --bin quality-check`
//! For release-mode latency: `cargo run -p cc-compiler --bin quality-check --release`

use cc_compiler::ContextCompiler;
use cc_frontend::FrontEnd;
use cc_jev::JevClassifier;
use cc_middleend::{estimate_quality, MiddleEnd};
use cc_mir::lowering;
use cc_types::{CompilerConfig, OptLevel};

fn main() {
    println!("╔══════════════════════════════════════════════════════════╗");
    println!("║         AgentQila — Quality Validation           ║");
    println!("╚══════════════════════════════════════════════════════════╝");
    println!();

    let inputs = build_test_inputs();

    for (name, input, task, key_symbols) in &inputs {
        run_benchmark(name, input, task.as_deref(), key_symbols);
    }

    println!("Done.");
}

/// Each input: (name, content, optional task, key symbols to check)
fn build_test_inputs() -> Vec<(String, String, Option<String>, Vec<String>)> {
    vec![
        (
            "Python Auth Module".to_string(),
            python_auth_project(),
            Some("login authentication security".to_string()),
            vec!["login".into(), "signup".into(), "validate_token".into(), "hash_password".into()],
        ),
        (
            "Duplicate-Heavy Code".to_string(),
            duplicate_heavy_input(),
            None,
            vec!["process_order".into(), "calculate_total".into()],
        ),
        (
            "Mixed Context (code + docs)".to_string(),
            mixed_context(),
            Some("API endpoint request handling".to_string()),
            vec!["handle_request".into(), "parse_body".into(), "endpoints".into()],
        ),
        (
            "Documentation-Heavy".to_string(),
            documentation_heavy(),
            None,
            vec!["Installation".into(), "Configuration".into(), "API".into()],
        ),
    ]
}

fn run_benchmark(
    name: &str,
    input: &str,
    task: Option<&str>,
    key_symbols: &[String],
) {
    let separator = "─".repeat(58);
    println!("┌{}┐", separator);
    println!("│ Input: {:<50}│", name);
    println!("└{}┘", separator);

    let budget = 100_000u32;

    // --- O0 ---
    let o0_config = CompilerConfig { level: OptLevel::O0, ..Default::default() };
    let o0 = ContextCompiler::new(o0_config, budget).compile(input).unwrap();

    // --- O1 ---
    let o1_config = CompilerConfig { level: OptLevel::O1, ..Default::default() };
    let o1 = ContextCompiler::new(o1_config, budget).compile(input).unwrap();

    // --- O2 (no task) ---
    let o2_config = CompilerConfig { level: OptLevel::O2, ..Default::default() };
    let o2 = ContextCompiler::new(o2_config.clone(), budget).compile(input).unwrap();

    // --- O2 quality score (build graphs manually) ---
    let quality_score = compute_quality_score(input);

    // --- O2 with task ---
    let o2_task = if let Some(t) = task {
        let compiler = ContextCompiler::new(
            CompilerConfig { level: OptLevel::O2, ..Default::default() },
            budget,
        );
        Some((t, compiler.compile_with_task(input, Some(t)).unwrap()))
    } else {
        None
    };

    // --- Manifest roundtrip ---
    let (_manifest_result, manifest) = ContextCompiler::new(
        CompilerConfig { level: OptLevel::O2, ..Default::default() },
        budget,
    ).compile_with_manifest(input).unwrap();
    let restore_ok = manifest.restore() == input;
    let summary = manifest.summary();

    // --- Print results ---
    println!(
        "  {:>12}  {:>8} tokens  ratio={:.2}  {:>7.1}ms",
        "O0:", o0.stats.output_tokens, o0.stats.compression_ratio, o0.stats.latency_ms
    );
    println!(
        "  {:>12}  {:>8} tokens  ratio={:.2}  {:>7.1}ms",
        "O1:", o1.stats.output_tokens, o1.stats.compression_ratio, o1.stats.latency_ms
    );
    println!(
        "  {:>12}  {:>8} tokens  ratio={:.2}  {:>7.1}ms  quality={:.2}",
        "O2:", o2.stats.output_tokens, o2.stats.compression_ratio, o2.stats.latency_ms,
        quality_score
    );
    if let Some((t, ref result)) = o2_task {
        println!(
            "  {:>12}  {:>8} tokens  ratio={:.2}  {:>7.1}ms",
            format!("O2+\"{}\":", truncate(t, 10)),
            result.stats.output_tokens, result.stats.compression_ratio, result.stats.latency_ms
        );
    }

    // --- Key symbol preservation ---
    let o2_text = o2.output.to_text();
    let task_text = o2_task.as_ref().map(|(_, r)| r.output.to_text());
    print!("  Key symbols: ");
    for (i, sym) in key_symbols.iter().enumerate() {
        if i > 0 { print!(", "); }
        let in_o2 = o2_text.contains(sym.as_str());
        let in_task = task_text.as_ref().map(|t| t.contains(sym.as_str()));
        match in_task {
            Some(true) => print!("{} ✓(task)", sym),
            Some(false) if in_o2 => print!("{} ✓(o2)", sym),
            _ if in_o2 => print!("{} ✓", sym),
            _ => print!("{} ✗", sym),
        }
    }
    println!();

    // --- Manifest info ---
    println!(
        "  Manifest:    restore={} | before={} after={} ratio={:.2}",
        if restore_ok { "✓" } else { "✗ FAIL" },
        summary.tokens_before, summary.tokens_after, summary.compression_ratio
    );

    // --- Compression improvement O1 -> O2 ---
    let o1_savings = 1.0 - o1.stats.compression_ratio;
    let o2_savings = 1.0 - o2.stats.compression_ratio;
    if o2_savings > o1_savings {
        println!(
            "  Improvement: O2 saves {:.0}% more tokens than O1",
            (o2_savings - o1_savings) * 100.0
        );
    } else {
        println!(
            "  Improvement: O2 did not compress beyond O1 (O1={:.0}%, O2={:.0}%)",
            o1_savings * 100.0, o2_savings * 100.0
        );
    }

    // --- Quality verdict ---
    let compression_pct = (1.0 - o2.stats.compression_ratio) * 100.0;
    let quality_ok = quality_score >= 0.95;
    let target_compression = compression_pct >= 30.0;
    print!("  Verdict:     ");
    if quality_ok && target_compression {
        println!("PASS — {:.0}% compression, {:.0}% quality retained", compression_pct, quality_score * 100.0);
    } else if quality_ok {
        println!("PARTIAL — quality OK ({:.0}%) but compression only {:.0}% (target: 30-60%)", quality_score * 100.0, compression_pct);
    } else {
        println!("WARN — quality={:.2} (target: >0.95), compression={:.0}%", quality_score, compression_pct);
    }

    // --- Show O2 output preview ---
    println!("  ┄┄┄ O2 output preview (first 500 chars) ┄┄┄");
    let preview: String = o2_text.chars().take(500).collect();
    for line in preview.lines() {
        println!("  │ {}", line);
    }
    if o2_text.len() > 500 {
        println!("  │ ... ({} more chars)", o2_text.len() - 500);
    }

    println!();
}

fn compute_quality_score(input: &str) -> f32 {
    let frontend = FrontEnd::new(Box::new(JevClassifier::new()));
    let tree = frontend.parse(input);
    let original_graph = lowering::lower(&tree);

    let mut optimized_graph = original_graph.clone();
    let config = CompilerConfig { level: OptLevel::O2, ..Default::default() };
    let middle_end = MiddleEnd::default_o2(None);
    middle_end.optimize(&mut optimized_graph, &config);

    // Print signal breakdown
    let orig_count = original_graph.node_count();
    let opt_count = optimized_graph.node_count();

    // Build merge map (same logic as estimate_quality)
    let mut merge_map: std::collections::HashMap<cc_mir::GraphNodeId, cc_mir::GraphNodeId> = std::collections::HashMap::new();
    for edge in optimized_graph.edges() {
        if let cc_mir::EdgeKind::SimilarTo(_) = edge.kind {
            merge_map.insert(edge.to, edge.from);
        }
    }
    let survived = |id: cc_mir::GraphNodeId| -> bool {
        optimized_graph.get_node(id).is_some()
            || merge_map.get(&id).is_some_and(|s| optimized_graph.get_node(*s).is_some())
    };

    let high_pri: Vec<_> = original_graph.nodes().filter(|n| n.priority > 0.7).collect();
    let high_survived = high_pri.iter().filter(|n| survived(n.id)).count();
    let s1 = if high_pri.is_empty() { 1.0 } else { high_survived as f32 / high_pri.len() as f32 };

    let dep_edges: Vec<_> = original_graph.edges().iter()
        .filter(|e| matches!(e.kind, cc_mir::EdgeKind::DependsOn)).collect();
    let s2 = if dep_edges.is_empty() {
        let s = original_graph.nodes().filter(|n| survived(n.id)).count();
        if orig_count == 0 { 1.0 } else { s as f32 / orig_count as f32 }
    } else {
        let intact = dep_edges.iter()
            .filter(|e| survived(e.from) && survived(e.to)).count();
        intact as f32 / dep_edges.len() as f32
    };

    let defs: Vec<_> = original_graph.nodes()
        .filter(|n| n.classification.structural_role == cc_types::StructuralRole::Definition).collect();
    let defs_survived = defs.iter().filter(|n| survived(n.id)).count();
    let s3 = if defs.is_empty() { 1.0 } else { defs_survived as f32 / defs.len() as f32 };

    println!("  Quality breakdown:");
    println!("    Nodes: {orig_count} → {opt_count} ({} removed, {} merged)", orig_count - opt_count, merge_map.len());
    println!("    S1 high-pri survival (50%): {:.2} ({high_survived}/{} nodes)", s1, high_pri.len());
    println!("    S2 dep-chain/survival (30%): {:.2} ({} dep edges)", s2, dep_edges.len());
    println!("    S3 definition survival (20%): {:.2} ({defs_survived}/{} definitions)", s3, defs.len());

    estimate_quality(&original_graph, &optimized_graph)
}

fn truncate(s: &str, max: usize) -> String {
    if s.len() <= max { s.to_string() } else { format!("{}…", &s[..max-1]) }
}

// ─── Test Inputs ───────────────────────────────────────────────────────────────

fn python_auth_project() -> String {
    r#"```python
# auth/models.py
import hashlib
import secrets
import datetime
from dataclasses import dataclass
from typing import Optional

SECRET_KEY = "super-secret-key-do-not-share"
TOKEN_EXPIRY_HOURS = 24
MAX_LOGIN_ATTEMPTS = 5

@dataclass
class User:
    id: int
    username: str
    email: str
    password_hash: str
    created_at: datetime.datetime
    is_active: bool = True
    login_attempts: int = 0

@dataclass
class Session:
    token: str
    user_id: int
    expires_at: datetime.datetime
    ip_address: Optional[str] = None

def hash_password(password: str, salt: Optional[str] = None) -> str:
    if salt is None:
        salt = secrets.token_hex(16)
    hashed = hashlib.sha256(f"{salt}{password}".encode()).hexdigest()
    return f"{salt}:{hashed}"

def verify_password(password: str, password_hash: str) -> bool:
    salt, expected = password_hash.split(":")
    actual = hash_password(password, salt).split(":")[1]
    return actual == expected

def validate_token(token: str, sessions: list) -> Optional[User]:
    for session in sessions:
        if session.token == token:
            if session.expires_at > datetime.datetime.now():
                return session.user_id
    return None

def login(username: str, password: str, users: list, sessions: list) -> Optional[str]:
    user = next((u for u in users if u.username == username), None)
    if user is None:
        return None
    if user.login_attempts >= MAX_LOGIN_ATTEMPTS:
        return None
    if not verify_password(password, user.password_hash):
        user.login_attempts += 1
        return None
    user.login_attempts = 0
    token = secrets.token_urlsafe(32)
    session = Session(
        token=token,
        user_id=user.id,
        expires_at=datetime.datetime.now() + datetime.timedelta(hours=TOKEN_EXPIRY_HOURS),
    )
    sessions.append(session)
    return token

def signup(username: str, email: str, password: str, users: list) -> Optional[User]:
    if any(u.username == username for u in users):
        return None
    if any(u.email == email for u in users):
        return None
    if len(password) < 8:
        return None
    user = User(
        id=len(users) + 1,
        username=username,
        email=email,
        password_hash=hash_password(password),
        created_at=datetime.datetime.now(),
    )
    users.append(user)
    return user

def logout(token: str, sessions: list) -> bool:
    for i, session in enumerate(sessions):
        if session.token == token:
            sessions.pop(i)
            return True
    return False
```

```python
# auth/utils.py
import re
import logging

logger = logging.getLogger(__name__)

def validate_email(email: str) -> bool:
    pattern = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'
    return bool(re.match(pattern, email))

def validate_username(username: str) -> bool:
    if len(username) < 3 or len(username) > 20:
        return False
    return bool(re.match(r'^[a-zA-Z0-9_]+$', username))

def sanitize_input(text: str) -> str:
    return text.strip().replace('<', '&lt;').replace('>', '&gt;')

def format_timestamp(dt) -> str:
    return dt.strftime('%Y-%m-%d %H:%M:%S')

def generate_error_response(code: int, message: str) -> dict:
    return {"error": {"code": code, "message": message}}

def generate_success_response(data: dict) -> dict:
    return {"success": True, "data": data}
```

```python
# auth/tests.py
import unittest
from auth.models import hash_password, verify_password, login, signup, User

class TestAuth(unittest.TestCase):
    def setUp(self):
        self.users = []
        self.sessions = []

    def test_hash_password_returns_salted_hash(self):
        result = hash_password("password123")
        self.assertIn(":", result)

    def test_verify_password_correct(self):
        hashed = hash_password("mypassword")
        self.assertTrue(verify_password("mypassword", hashed))

    def test_verify_password_incorrect(self):
        hashed = hash_password("mypassword")
        self.assertFalse(verify_password("wrongpassword", hashed))

    def test_signup_creates_user(self):
        user = signup("testuser", "test@example.com", "password123", self.users)
        self.assertIsNotNone(user)
        self.assertEqual(user.username, "testuser")

    def test_signup_rejects_duplicate_username(self):
        signup("testuser", "test1@example.com", "password123", self.users)
        result = signup("testuser", "test2@example.com", "password456", self.users)
        self.assertIsNone(result)

    def test_login_returns_token(self):
        signup("testuser", "test@example.com", "password123", self.users)
        token = login("testuser", "password123", self.users, self.sessions)
        self.assertIsNotNone(token)

    def test_login_wrong_password_returns_none(self):
        signup("testuser", "test@example.com", "password123", self.users)
        result = login("testuser", "wrongpassword", self.users, self.sessions)
        self.assertIsNone(result)
```
"#.to_string()
}

fn duplicate_heavy_input() -> String {
    let mut parts = Vec::new();
    // Several near-duplicate order processing functions
    for variant in &["standard", "express", "priority", "bulk", "wholesale", "retail"] {
        parts.push(format!(
r#"def process_{variant}_order(order_id, items, customer):
    total = 0
    for item in items:
        total += item.price * item.quantity
    if customer.is_member:
        total *= 0.9
    log.info(f"Processing {variant} order {{order_id}} for {{total}}")
    db.save_order(order_id, items, total, "{variant}")
    notify_customer(customer, order_id, total)
    return {{"order_id": order_id, "total": total, "type": "{variant}"}}

"#));
    }

    // Some unique functions
    parts.push(r#"def calculate_total(items):
    subtotal = sum(item.price * item.quantity for item in items)
    tax = subtotal * 0.08
    return subtotal + tax

def apply_discount(total, discount_code):
    discounts = {"SAVE10": 0.10, "SAVE20": 0.20, "VIP": 0.15}
    rate = discounts.get(discount_code, 0)
    return total * (1 - rate)

def validate_inventory(items):
    for item in items:
        stock = db.get_stock(item.sku)
        if stock < item.quantity:
            raise InsufficientStockError(item.sku, stock, item.quantity)
    return True
"#.to_string());

    format!("```python\n{}\n```", parts.join(""))
}

fn mixed_context() -> String {
    r#"# API Documentation

## Overview
This API provides RESTful endpoints for managing users and resources.
All endpoints require authentication via Bearer token.

## Authentication
Send a POST request to `/auth/login` with username and password.
The response includes a JWT token valid for 24 hours.

## Endpoints

### GET /api/users
Returns a list of all users. Supports pagination via `page` and `limit` query params.

### POST /api/users
Create a new user. Required fields: `username`, `email`, `password`.

### GET /api/users/:id
Returns a single user by ID.

### PUT /api/users/:id
Update a user. Partial updates supported.

### DELETE /api/users/:id
Soft-delete a user. Sets `is_active` to false.

---

```python
# server/handlers.py
from flask import request, jsonify
from auth.models import validate_token

def handle_request(func):
    def wrapper(*args, **kwargs):
        token = request.headers.get('Authorization', '').replace('Bearer ', '')
        user = validate_token(token)
        if user is None:
            return jsonify({"error": "Unauthorized"}), 401
        request.current_user = user
        try:
            return func(*args, **kwargs)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            logger.error(f"Unhandled error: {e}")
            return jsonify({"error": "Internal server error"}), 500
    return wrapper

def parse_body(required_fields):
    body = request.get_json()
    if body is None:
        raise ValueError("Request body must be JSON")
    missing = [f for f in required_fields if f not in body]
    if missing:
        raise ValueError(f"Missing required fields: {', '.join(missing)}")
    return body

@handle_request
def list_users():
    page = request.args.get('page', 1, type=int)
    limit = request.args.get('limit', 20, type=int)
    users = db.get_users(page=page, limit=limit)
    return jsonify({"users": [u.to_dict() for u in users]})

@handle_request
def create_user():
    body = parse_body(['username', 'email', 'password'])
    user = signup(body['username'], body['email'], body['password'])
    if user is None:
        raise ValueError("Username or email already taken")
    return jsonify(user.to_dict()), 201

@handle_request
def get_user(user_id):
    user = db.get_user(user_id)
    if user is None:
        return jsonify({"error": "Not found"}), 404
    return jsonify(user.to_dict())
```

**User question:** How do I add rate limiting to the API endpoints?

**Assistant:** You can add rate limiting using Flask-Limiter. Here's how:

1. Install: `pip install Flask-Limiter`
2. Configure in your app factory
3. Apply decorators to endpoints

The `handle_request` decorator in `handlers.py` is the best place to add it since all endpoints already go through it.
"#.to_string()
}

fn documentation_heavy() -> String {
    r#"# Project Setup Guide

## Installation

### Prerequisites
- Python 3.9 or higher
- PostgreSQL 14+
- Redis 6+
- Docker (optional, for containerized deployment)

### Quick Start
```bash
git clone https://github.com/example/project.git
cd project
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env with your database credentials
python manage.py migrate
python manage.py runserver
```

## Configuration

### Environment Variables
| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| DATABASE_URL | Yes | - | PostgreSQL connection string |
| REDIS_URL | No | redis://localhost:6379 | Redis connection string |
| SECRET_KEY | Yes | - | Django secret key |
| DEBUG | No | False | Enable debug mode |
| LOG_LEVEL | No | INFO | Logging level |
| ALLOWED_HOSTS | Yes | - | Comma-separated list of allowed hosts |
| CORS_ORIGINS | No | * | CORS allowed origins |
| MAX_UPLOAD_SIZE | No | 10MB | Maximum file upload size |
| SESSION_TIMEOUT | No | 3600 | Session timeout in seconds |
| RATE_LIMIT | No | 100/hour | API rate limit per user |

### Database Setup
```sql
CREATE DATABASE myproject;
CREATE USER myuser WITH PASSWORD 'mypassword';
GRANT ALL PRIVILEGES ON DATABASE myproject TO myuser;
```

## API Reference

### Authentication
All API endpoints require a Bearer token in the Authorization header.
Tokens are obtained by calling POST /api/auth/login.

### Error Format
All errors follow this format:
```json
{
  "error": {
    "code": 400,
    "message": "Human-readable error message",
    "details": {}
  }
}
```

### Rate Limiting
API requests are rate-limited to 100 requests per hour per authenticated user.
Rate limit headers are included in every response:
- X-RateLimit-Limit: Maximum requests per window
- X-RateLimit-Remaining: Requests remaining in current window
- X-RateLimit-Reset: Unix timestamp when the window resets

## Deployment

### Docker
```dockerfile
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
CMD ["gunicorn", "project.wsgi:application", "--bind", "0.0.0.0:8000"]
```

### Production Checklist
- [ ] Set DEBUG=False
- [ ] Configure proper SECRET_KEY
- [ ] Set up SSL/TLS
- [ ] Configure backup strategy
- [ ] Set up monitoring and alerting
- [ ] Configure log rotation
- [ ] Review CORS settings
- [ ] Enable rate limiting
- [ ] Set up CDN for static files
- [ ] Configure database connection pooling

## Troubleshooting

### Common Issues

**Database connection refused:**
Check that PostgreSQL is running and DATABASE_URL is correct.

**Redis timeout:**
Ensure Redis is running. Check REDIS_URL configuration.

**Migration errors:**
Try running `python manage.py migrate --run-syncdb` to sync the database.

**Static files not loading:**
Run `python manage.py collectstatic` and check your STATIC_URL setting.
"#.to_string()
}
