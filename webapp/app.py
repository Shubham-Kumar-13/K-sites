"""
K-Sites Web Application - Enhanced Version
Flask backend for the K-Sites safe gene selection tool
"""

import os
import sys
import hmac
import json
import uuid
import logging
import queue
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Any, Optional

from flask import Flask, render_template, request, jsonify, send_file, redirect, url_for, session, flash
from flask_cors import CORS
from flask_sqlalchemy import SQLAlchemy
from functools import wraps

# Add parent directory to path for K-Sites imports
sys.path.insert(0, str(Path(__file__).parent.parent))

# Import K-Sites modules
from k_sites.data_retrieval.organism_resolver import resolve_organism, search_organisms, search_organisms_ncbi
from k_sites.data_retrieval.go_gene_mapper import get_genes_for_go_term, search_go_terms
from k_sites.data_retrieval.cache import start_cache_tracking, get_cache_events
from k_sites.workflow.pipeline import JobCancelled, run_k_sites_pipeline
from k_sites.reporting.report_generator import generate_html_report
from k_sites.reporting.csv_export import generate_comprehensive_csv_report
from k_sites.knockout_evidence import default_provider

# Import webapp utilities
from utils.hierarchical_data import (
    search_organisms_by_kingdom, search_go_terms_by_category,
    get_kingdoms, get_go_categories
)
from utils.help_content import ANALYTICAL_TERMS, METHODOLOGY_SECTIONS, FAQ_ITEMS
from utils.potential_candidates import select_potential_candidates

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Flask app configuration
app = Flask(__name__, template_folder='templates', static_folder='static')

# Hosted mode: when KSITES_ACCESS_TOKEN is set, this server is an API-only backend for the
# GitHub Pages front-end. Every API call must carry the lab access token, and only the
# listed origins may call it from a browser.
ACCESS_TOKEN = os.environ.get('KSITES_ACCESS_TOKEN', '').strip()
HOSTED_MODE = bool(ACCESS_TOKEN)
ALLOWED_ORIGINS = [o.strip().rstrip('/') for o in os.environ.get('KSITES_ALLOWED_ORIGINS', '').split(',') if o.strip()]
MAX_PARALLEL_JOBS = max(1, int(os.environ.get('KSITES_MAX_PARALLEL_JOBS', '6')))
MAX_QUEUE_SIZE = max(1, int(os.environ.get('KSITES_MAX_QUEUE_SIZE', '50')))
RAG_MODES = {'off', 'fast', 'in_depth'}

if HOSTED_MODE:
    CORS(app,
         origins=ALLOWED_ORIGINS,
         methods=['GET', 'POST', 'OPTIONS', 'DELETE'],
         allow_headers=['Content-Type', 'X-KSites-Token', 'X-KSites-User-Name', 'X-KSites-User-Email', 'ngrok-skip-browser-warning'],
         expose_headers=['Content-Disposition'])
    if not ALLOWED_ORIGINS:
        logger.warning("KSITES_ACCESS_TOKEN is set but KSITES_ALLOWED_ORIGINS is empty: "
                       "browsers will be blocked. Set it to your GitHub Pages address.")
else:
    CORS(app)

app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY') or os.urandom(24)
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024

# Database configuration
# KSITES_DATA_DIR lets a deployment keep the database and results on a writable disk.
# KSITES_DATABASE_URI overrides the default SQLite file (e.g. postgresql+psycopg2://user:pass@host/db).
RESULTS_DIR = Path(os.environ.get('KSITES_DATA_DIR') or Path(__file__).parent / 'results')
RESULTS_DIR.mkdir(parents=True, exist_ok=True)
DATABASE_URI = os.environ.get('KSITES_DATABASE_URI') or f'sqlite:///{RESULTS_DIR}/ksites_jobs.db'
app.config['SQLALCHEMY_DATABASE_URI'] = DATABASE_URI
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

# Initialize extensions
db = SQLAlchemy(app)

# Default NCBI contact email if the deployment has not set one.
os.environ.setdefault('K_SITES_NCBI_EMAIL', 'user@example.com')

# Preload organisms in background for faster response
def _preload_organisms():
    """Preload organisms from KEGG in background."""
    try:
        from utils.hierarchical_data import fetch_kegg_organisms
        logger.info("Preloading organisms from KEGG...")
        fetch_kegg_organisms()
        logger.info("Organisms preloaded successfully")
    except Exception as e:
        logger.warning(f"Could not preload organisms: {e}")

# Start preload in background thread
preload_thread = threading.Thread(target=_preload_organisms, daemon=True)
preload_thread.start()


# ============================================================================
# Database Models
# ============================================================================

class User(db.Model):
    """Database model for users"""
    __tablename__ = 'users'
    
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    email = db.Column(db.String(200), nullable=False, unique=True)
    institute = db.Column(db.String(300), nullable=False)
    country = db.Column(db.String(100), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    last_login = db.Column(db.DateTime, default=datetime.utcnow)
    
    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'email': self.email,
            'institute': self.institute,
            'country': self.country,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'last_login': self.last_login.isoformat() if self.last_login else None
        }


class AnalysisJob(db.Model):
    """Database model for analysis jobs"""
    __tablename__ = 'analysis_jobs'
    
    id = db.Column(db.String(36), primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    status = db.Column(db.String(20), default='pending')
    current_step = db.Column(db.String(100))
    progress_percent = db.Column(db.Integer, default=0)
    estimated_completion = db.Column(db.DateTime)
    
    # User info (linked to User model)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    user_email = db.Column(db.String(200))
    
    # Input parameters
    organism = db.Column(db.String(200), nullable=False)
    taxid = db.Column(db.String(20))
    go_term = db.Column(db.String(20), nullable=False)
    go_term_name = db.Column(db.String(500))
    max_genes = db.Column(db.Integer, default=10)
    max_pleiotropy = db.Column(db.Integer, default=5)
    evidence_filter = db.Column(db.String(20), default='experimental')
    predict_phenotypes = db.Column(db.Boolean, default=False)
    knockout_context = db.Column(db.String(20), default='auto')   # auto, cells or organism
    selected_databases = db.Column(db.Text)
    rag_mode = db.Column(db.String(20), default='off')
    llm_provider = db.Column(db.String(50))
    llm_api_key = db.Column(db.String(500))
    
    # Results
    total_genes_found = db.Column(db.Integer)
    genes_processed = db.Column(db.Integer)
    results_path = db.Column(db.String(500))
    error_message = db.Column(db.Text)
    cancel_requested = db.Column(db.Boolean, default=False)

    def selected_rag_mode(self):
        return self.rag_mode or ('fast' if self.predict_phenotypes else 'off')
    
    def to_dict(self):
        rag_mode = self.selected_rag_mode()
        return {
            'id': self.id,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None,
            'status': self.status,
            'current_step': self.current_step,
            'progress_percent': self.progress_percent,
            'estimated_completion': self.estimated_completion.isoformat() if self.estimated_completion else None,
            'user_id': self.user_id,
            'user_email': self.user_email,
            'organism': self.organism,
            'taxid': self.taxid,
            'go_term': self.go_term,
            'go_term_name': self.go_term_name,
            'max_genes': self.max_genes,
            'max_pleiotropy': self.max_pleiotropy,
            'evidence_filter': self.evidence_filter,
            'predict_phenotypes': rag_mode != 'off',
            'rag_mode': rag_mode,
            'knockout_context': self.knockout_context or 'auto',
            'selected_databases': json.loads(self.selected_databases) if self.selected_databases else [],
            'total_genes_found': self.total_genes_found,
            'genes_processed': self.genes_processed,
            'results_path': self.results_path,
            'error_message': self.error_message,
            'cancel_requested': bool(self.cancel_requested)
        }


# Initialize database
with app.app_context():
    db.create_all()
    try:
        # a database made by an older version lacks the knockout_context column
        from sqlalchemy import inspect
        inspector = inspect(db.engine)
        if inspector.has_table('analysis_jobs'):
            column_names = {col['name'] for col in inspector.get_columns('analysis_jobs')}
            if 'knockout_context' not in column_names:
                db.session.execute(db.text("ALTER TABLE analysis_jobs ADD COLUMN knockout_context VARCHAR(20) DEFAULT 'auto'"))
                db.session.commit()
            if 'rag_mode' not in column_names:
                db.session.execute(db.text("ALTER TABLE analysis_jobs ADD COLUMN rag_mode VARCHAR(20) DEFAULT 'off'"))
                db.session.commit()
            if 'llm_provider' not in column_names:
                db.session.execute(db.text("ALTER TABLE analysis_jobs ADD COLUMN llm_provider VARCHAR(50)"))
                db.session.commit()
            if 'llm_api_key' not in column_names:
                db.session.execute(db.text("ALTER TABLE analysis_jobs ADD COLUMN llm_api_key VARCHAR(500)"))
                db.session.commit()
            if 'cancel_requested' not in column_names:
                db.session.execute(db.text("ALTER TABLE analysis_jobs ADD COLUMN cancel_requested BOOLEAN DEFAULT FALSE"))
                db.session.commit()
    except Exception as migration_error:
        db.session.rollback()
        logger.warning(f"Could not add the required columns: {migration_error}")
    try:
        interrupted = AnalysisJob.query.filter(AnalysisJob.status.in_(['pending', 'queued', 'running'])).all()
        for stale in interrupted:
            stale.status = 'failed'
            stale.current_step = 'Failed'
            stale.error_message = 'The server restarted while this job was running. Please submit it again.'
            stale.llm_api_key = None  # clear temporary keys left by a crash/restart
        if interrupted:
            db.session.commit()
    except Exception as startup_error:  # a fresh database may not have every column yet
        db.session.rollback()
        logger.warning(f"Could not clean up interrupted jobs: {startup_error}")


# ============================================================================
# Login Required Decorator
# ============================================================================

def _token_is_valid() -> bool:
    """True when hosted mode is on and the request carries the correct access token."""
    if not HOSTED_MODE:
        return False
    supplied = request.headers.get('X-KSites-Token', '')
    return hmac.compare_digest(supplied.encode('utf-8'), ACCESS_TOKEN.encode('utf-8'))


def login_required(f):
    """Decorator to require login (local session) or the lab access token (hosted mode)"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if HOSTED_MODE:
            if not _token_is_valid():
                return jsonify({'error': 'Authentication required: missing or wrong access token'}), 401
        elif 'user_id' not in session:
            if request.path.startswith('/api/'):
                return jsonify({'error': 'Authentication required'}), 401
            return redirect(url_for('login', next=request.url))
        return f(*args, **kwargs)
    return decorated_function


def track_cache_status(f):
    """Decorator that records HTTP cache hit/miss events and adds them to the JSON response."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        start_cache_tracking()
        response = f(*args, **kwargs)
        events = get_cache_events()
        if events and isinstance(response, tuple):
            body, status, *rest = response
            if hasattr(body, 'json'):
                try:
                    data = body.get_json()
                    if isinstance(data, dict):
                        data['external_status'] = {
                            'cache_hits': sum(1 for e in events if e['type'] == 'cache_hit'),
                            'cache_misses': sum(1 for e in events if e['type'] == 'cache_miss'),
                        }
                        response = (jsonify(data), status, *rest)
                except Exception:
                    pass
        elif events and hasattr(response, 'json'):
            try:
                data = response.get_json()
                if isinstance(data, dict):
                    data['external_status'] = {
                        'cache_hits': sum(1 for e in events if e['type'] == 'cache_hit'),
                        'cache_misses': sum(1 for e in events if e['type'] == 'cache_miss'),
                    }
                    response = jsonify(data)
            except Exception:
                pass
        return response
    return decorated_function


@app.before_request
def hosted_mode_api_only():
    """In hosted mode the pages live on GitHub Pages; this server only answers API calls."""
    if not HOSTED_MODE or request.path.startswith('/api/'):
        return None
    return (
        "K-Sites backend is running. Open the K-Sites website to use it.\n", 200,
        {'Content-Type': 'text/plain; charset=utf-8'}
    )


@app.route('/api/health')
def health():
    """Open endpoint the website uses to wake the backend and check it is reachable."""
    return jsonify({'status': 'ok', 'hosted': HOSTED_MODE, 'version': '1.2.1'})


@app.route('/api/auth/check')
@login_required
def auth_check():
    """Lets the website confirm that the access token it holds is accepted."""
    return jsonify({'ok': True, 'hosted': HOSTED_MODE})


# ============================================================================
# Routes - Authentication
# ============================================================================

@app.route('/login', methods=['GET', 'POST'])
def login():
    """Login/Registration page"""
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        email = request.form.get('email', '').strip()
        institute = request.form.get('institute', '').strip()
        country = request.form.get('country', '').strip()
        
        # Validate inputs
        if not all([name, email, institute, country]):
            flash('All fields are required.', 'error')
            return render_template('login.html')
        
        # Check if user exists
        user = User.query.filter_by(email=email).first()
        
        if user:
            # Update last login
            user.last_login = datetime.utcnow()
        else:
            # Create new user
            user = User(
                name=name,
                email=email,
                institute=institute,
                country=country
            )
            db.session.add(user)
        
        db.session.commit()
        
        # Set session
        session['user_id'] = user.id
        session['user_name'] = user.name
        session['user_email'] = user.email
        
        flash(f'Welcome, {user.name}!', 'success')
        
        # Redirect to next page or index
        next_page = request.args.get('next')
        if next_page:
            return redirect(next_page)
        return redirect(url_for('index'))
    
    # If already logged in, redirect to index
    if 'user_id' in session:
        return redirect(url_for('index'))
    
    return render_template('login.html')


@app.route('/logout')
def logout():
    """Logout user"""
    session.clear()
    flash('You have been logged out.', 'info')
    return redirect(url_for('login'))


@app.route('/profile')
@login_required
def profile():
    """User profile page"""
    user = User.query.get(session['user_id'])
    if not user:
        session.clear()
        return redirect(url_for('login'))
    return render_template('profile.html', user=user)


# ============================================================================
# Routes - Main Pages
# ============================================================================

@app.route('/')
@login_required
def index():
    """Main page with analysis form"""
    return render_template('index.html', user_name=session.get('user_name'))


@app.route('/results/<job_id>')
@login_required
def view_results(job_id):
    """View analysis results page"""
    job = AnalysisJob.query.get(job_id)
    if not job:
        return render_template('error.html', message='Job not found'), 404
    return render_template('results.html', job=job.to_dict())


@app.route('/jobs')
@login_required
def list_jobs():
    """List all analysis jobs"""
    return render_template('jobs.html')


@app.route('/help')
@login_required
def help_page():
    """Help and documentation page"""
    return render_template('help.html',
                          analytical_terms=ANALYTICAL_TERMS,
                          methodology_sections=METHODOLOGY_SECTIONS,
                          faq_items=FAQ_ITEMS)


@app.route('/validation')
@login_required
def validation_page():
    """How the measured knockout evidence was checked against published knockouts (VALIDATION.md)."""
    from utils.markdown_lite import render
    report = Path(__file__).resolve().parent.parent / 'VALIDATION.md'
    if report.exists():
        body = render(report.read_text(encoding='utf-8'))
    else:
        body = '<p>The validation report has not been generated yet (run tools/evaluate_knockout_evidence.py).</p>'
    return render_template('validation.html', validation_html=body)


# ============================================================================
# API Endpoints - Hierarchical Selection
# ============================================================================

@app.route('/api/organisms/kingdoms')
@login_required
def get_organism_kingdoms():
    """Get list of organism kingdoms/categories"""
    return jsonify({'kingdoms': get_kingdoms()})


@app.route('/api/organisms/by-kingdom')
@login_required
def get_organisms_by_kingdom():
    """Get organisms filtered by kingdom with optional search"""
    kingdom = request.args.get('kingdom')
    query = request.args.get('q', '').strip()
    
    results = search_organisms_by_kingdom(kingdom, query if query else None)
    return jsonify({'results': results, 'kingdom': kingdom, 'query': query})


@app.route('/api/organisms/ncbi-search')
@login_required
@track_cache_status
def search_organisms_ncbi_api():
    """Search NCBI Taxonomy for organisms by name or TaxID."""
    query = request.args.get('q', '').strip()
    if len(query) < 2:
        return jsonify({'results': [], 'query': query})
    
    try:
        results = search_organisms_ncbi(query, limit=10)
        return jsonify({'results': results, 'query': query})
    except Exception as e:
        logger.warning(f"NCBI organism search failed: {e}")
        return jsonify({'results': [], 'query': query, 'error': str(e)})


@app.route('/api/go-terms/categories')
@login_required
def get_go_categories_api():
    """Get list of GO term categories/namespaces"""
    return jsonify({'categories': get_go_categories()})


@app.route('/api/go-terms/by-category')
@login_required
def get_go_terms_by_category():
    """Get GO terms filtered by category with optional search"""
    category = request.args.get('category')
    query = request.args.get('q', '').strip()
    
    results = search_go_terms_by_category(category, query if query else None)
    return jsonify({'results': results, 'category': category, 'query': query})


# ============================================================================
# API Endpoints - Legacy Search (for backwards compatibility)
# ============================================================================

@app.route('/api/organisms/search')
@login_required
@track_cache_status
def search_organisms_api():
    """Search for organisms by scientific name (legacy)"""
    query = request.args.get('q', '').strip()
    
    if len(query) < 2:
        return jsonify({'results': []})
    
    results = search_organisms_by_kingdom(None, query)
    return jsonify({'results': results, 'query': query})


@app.route('/api/go-terms/search')
@login_required
@track_cache_status
def search_go_terms_api():
    """Search for GO terms by keyword or ID (legacy)"""
    query = request.args.get('q', '').strip()
    
    if len(query) < 2:
        return jsonify({'results': []})
    
    results = search_go_terms_by_category(None, query)
    return jsonify({'results': results, 'query': query})


# ============================================================================
# API Endpoints - Databases & Configuration
# ============================================================================

@app.route('/api/evidence/coverage')
@login_required
def evidence_coverage():
    """Whether measured knockout data exist for an organism (shown on the form before the run)."""
    from k_sites.knockout_evidence import default_provider, EvidenceUnavailable
    taxid = str(request.args.get('taxid', ''))
    try:
        provider = default_provider()
        if provider is None:
            return jsonify({'taxid': taxid, 'available': False, 'covered': False})
        organism = provider.organism(taxid)
        if organism is None:
            return jsonify({'taxid': taxid, 'available': True, 'covered': False, 'version': provider.index.get('built')})
        info = organism.info
        return jsonify({'taxid': taxid, 'available': True, 'covered': True, 'name': info.get('name'),
                        'genes': info.get('genes', len(organism.genes)), 'measured': info.get('measured'),
                        'layers': info.get('layers', []),
                        'distant': bool(info.get('distant')), 'reliability': info.get('reliability'),
                        'version': provider.index.get('built')})
    except Exception as error:   # the note is only a courtesy
        logger.warning(f"Could not read the knockout evidence coverage: {error}")
        return jsonify({'taxid': taxid, 'available': False, 'covered': False})


@app.route('/api/evidence/details')
@login_required
def evidence_details():
    """Traceable experiment-level evidence; never used to change the scoring verdict."""
    taxid = request.args.get('taxid', '').strip()
    symbol = request.args.get('symbol', '').strip().upper()
    if not taxid.isdigit() or not symbol:
        return jsonify({'error': 'A numeric taxid and a gene symbol are required'}), 400
    directory = Path(os.environ.get('KSITES_EVIDENCE_DETAILS_DIR', str(RESULTS_DIR / 'evidence-details')))
    sqlite_path = directory / f'{taxid}.sqlite'
    if sqlite_path.exists():
        with sqlite3.connect(sqlite_path) as connection:
            metadata = dict(connection.execute("SELECT key, value FROM metadata").fetchall())
            row = connection.execute("SELECT payload FROM genes WHERE symbol = ?", (symbol,)).fetchone()
        if row is None:
            return jsonify({'available': True, 'covered': False, 'taxid': taxid, 'symbol': symbol,
                            'version': metadata.get('built')}), 404
        return jsonify({'available': True, 'covered': True, 'taxid': taxid, 'symbol': symbol,
                        'version': metadata.get('built'), 'pilot': json.loads(metadata.get('pilot', '{}')),
                        'evidence': json.loads(row[0])})
    path = directory / f'{taxid}.json'
    if not path.exists():
        return jsonify({'available': False, 'covered': False, 'taxid': taxid}), 404
    data = json.loads(path.read_text(encoding='utf-8'))
    record = data.get('genes', {}).get(symbol)
    if record is None:
        return jsonify({'available': True, 'covered': False, 'taxid': taxid, 'symbol': symbol,
                        'version': data.get('built')}), 404
    return jsonify({'available': True, 'covered': True, 'taxid': taxid, 'symbol': symbol,
                    'version': data.get('built'), 'pilot': data.get('pilot'), 'evidence': record})


@app.route('/api/evidence/details/available')
@login_required
def evidence_details_available():
    """Return the taxids that currently have a built detailed-evidence file."""
    directory = Path(os.environ.get('KSITES_EVIDENCE_DETAILS_DIR', str(RESULTS_DIR / 'evidence-details')))
    taxids = set()
    if directory.exists():
        for path in directory.iterdir():
            if path.suffix in ('.sqlite', '.json') and path.stem.isdigit():
                taxids.add(path.stem)
    return jsonify({'taxids': sorted(taxids)})


@app.route('/api/databases')
@login_required
def get_databases():
    """Get list of available databases for analysis"""
    databases = [
        {
            'id': 'quickgo',
            'name': 'QuickGO',
            'description': 'Gene Ontology annotations from EBI',
            'enabled': True,
            'required': True
        },
        {
            'id': 'uniprot',
            'name': 'UniProt',
            'description': 'Protein knowledgebase with functional annotation',
            'enabled': True,
            'required': False
        },
        {
            'id': 'mygene',
            'name': 'MyGene.info',
            'description': 'Aggregated gene and GO annotation service',
            'enabled': True,
            'required': False
        },
        {
            'id': 'ncbi',
            'name': 'NCBI Gene',
            'description': 'Entrez Gene records with GO annotations',
            'enabled': True,
            'required': False
        },
    ]
    
    return jsonify({'databases': databases})


# ============================================================================
# API Endpoints - Analysis
# ============================================================================

@app.route('/api/analyze/validate', methods=['POST'])
@login_required
@track_cache_status
def validate_analysis():
    """Validate analysis parameters before starting"""
    data = request.json
    
    organism = data.get('organism', '').strip()
    go_term = data.get('go_term', '').strip()
    max_genes = int(data.get('max_genes', 10))
    evidence_filter = data.get('evidence_filter', 'experimental')
    max_pleiotropy = data.get('max_pleiotropy', 5)
    knockout_context = data.get('knockout_context', 'auto')
    rag_mode = data.get('rag_mode')
    if rag_mode is None:
        rag_mode = 'fast' if data.get('predict_phenotypes', False) else 'off'

    errors = []
    warnings = []
    
    # Validate organism
    if not organism:
        errors.append('Organism is required')
    
    # Validate GO term
    if not go_term:
        errors.append('GO term is required')
    elif not go_term.upper().startswith('GO:'):
        errors.append('GO term must be in format GO:XXXXXXX')
    
    # Validate pleiotropy cutoff (the 0-10 pleiotropy score)
    try:
        if not 0 <= int(max_pleiotropy) <= 10:
            errors.append('Max pleiotropy must be between 0 and 10')
    except (TypeError, ValueError):
        errors.append('Max pleiotropy must be a number between 0 and 10')
    
    # Validate evidence type
    if evidence_filter not in ('experimental', 'computational', 'all'):
        errors.append('Evidence filter must be experimental, computational or all')
    if knockout_context not in ('auto', 'cells', 'organism'):
        errors.append('Knockout context must be auto, cells or organism')
    if rag_mode not in RAG_MODES:
        errors.append('RAG mode must be off, fast or in_depth')
    
    # Validate max_genes
    if max_genes < 1:
        errors.append('Maximum genes must be at least 1')
    elif max_genes > 500:
        errors.append('Genes to report must be at most 500')
    
    # Check gene count estimate
    try:
        if organism and go_term:
            organism_info = resolve_organism(organism)
            taxid = organism_info['taxid']
            genes = get_genes_for_go_term(go_term, taxid, evidence_filter=evidence_filter)
            total_genes = len(genes)
            
            if total_genes == 0:
                errors.append(f'No genes found for {go_term} in {organism}. Try a different GO term or organism.')
            elif max_genes > total_genes:
                warnings.append(f'Only {total_genes} genes available. Analysis will use all available genes.')
            elif total_genes > max_genes:
                warnings.append(f'{total_genes} genes found. All are assessed; the report shows the {max_genes} safest by measured '
                                f'knockout evidence and composite score, and lists the rest as not shown.')
            
            # Estimate time with organism evidence coverage and selected databases.
            try:
                provider = default_provider()
                organism_record = provider.organism(taxid) if provider else None
                has_measured_evidence = organism_record is not None
            except Exception:
                has_measured_evidence = False

            databases = data.get('databases') or []
            estimated_seconds = estimate_analysis_time(
                total_genes,
                rag_mode=rag_mode,
                has_measured_evidence=has_measured_evidence,
                database_count=max(1, len(databases))
            )

            return jsonify({
                'valid': len(errors) == 0,
                'errors': errors,
                'warnings': warnings,
                'gene_count': total_genes,
                'organism_resolved': organism_info.get('scientific_name'),
                'taxid': taxid,
                'estimated_time_seconds': estimated_seconds,
                'estimated_time_formatted': format_duration(estimated_seconds)
            })
            
    except Exception as e:
        logger.warning(f"Could not validate gene count: {e}")
        warnings.append(f'Could not validate gene count: {str(e)}')
    
    return jsonify({
        'valid': len(errors) == 0,
        'errors': errors,
        'warnings': warnings
    })


def estimate_analysis_time(
    num_genes: int,
    predict_phenotypes: bool = False,
    has_measured_evidence: bool = False,
    database_count: int = 1,
    rag_mode: Optional[str] = None,
) -> int:
    """Estimate runtime for all discovered genes; report size does not limit RAG."""
    rag_mode = rag_mode or ('fast' if predict_phenotypes else 'off')
    base_per_gene = 2.3 if has_measured_evidence else 4.0
    per_gene_time = base_per_gene + 0.4 * max(0, database_count - 1)
    fixed_seconds = 20
    if rag_mode == 'fast':
        per_gene_time += float(os.environ.get('KSITES_RAG_FAST_SECONDS_PER_GENE', '15'))
        fixed_seconds += 10
    elif rag_mode == 'in_depth':
        per_gene_time += float(os.environ.get('KSITES_RAG_DEEP_SECONDS_PER_GENE', '45'))
        fixed_seconds += 20
    return int(fixed_seconds + num_genes * per_gene_time)


def format_duration(seconds: int) -> str:
    """Format duration in human-readable format with minute/second precision."""
    if seconds < 60:
        return f"{seconds} seconds"
    elif seconds < 3600:
        minutes = seconds // 60
        secs = seconds % 60
        if secs == 0:
            return f"{minutes} minute{'s' if minutes > 1 else ''}"
        return f"{minutes} minute{'s' if minutes > 1 else ''} {secs} second{'s' if secs > 1 else ''}"
    else:
        hours = seconds // 3600
        remainder = seconds % 3600
        minutes = remainder // 60
        secs = remainder % 60
        parts = [f"{hours} hour{'s' if hours > 1 else ''}"]
        if minutes:
            parts.append(f"{minutes} min")
        if secs:
            parts.append(f"{secs} sec")
        return ' '.join(parts)


@app.route('/api/analyze/start', methods=['POST'])
@login_required
@track_cache_status
def start_analysis():
    """Start a new analysis job"""
    data = request.json
    rag_mode = data.get('rag_mode')
    if rag_mode is None:
        rag_mode = 'fast' if data.get('predict_phenotypes', False) else 'off'
    if rag_mode not in RAG_MODES:
        return jsonify({'success': False, 'error': 'RAG mode must be off, fast or in_depth'}), 400

    try:
        # Generate job ID
        job_id = str(uuid.uuid4())
        
        # Estimate completion time based on every gene of the GO term, not just max_genes.
        try:
            organism_info = resolve_organism(data.get('organism', ''))
            taxid = data.get('taxid') or organism_info['taxid']
            genes_for_estimate = get_genes_for_go_term(
                data.get('go_term', ''), taxid,
                evidence_filter=data.get('evidence_filter', 'experimental')
            )
            gene_count_for_estimate = len(genes_for_estimate)
        except Exception as e:
            logger.warning(f"Could not count genes for time estimate: {e}")
            taxid = data.get('taxid')
            gene_count_for_estimate = int(data.get('max_genes', 10))

        try:
            provider = default_provider()
            organism_record = provider.organism(taxid) if provider and taxid else None
            has_measured_evidence = organism_record is not None
        except Exception:
            has_measured_evidence = False
        databases = data.get('databases') or ['quickgo']
        estimated_seconds = estimate_analysis_time(
            gene_count_for_estimate,
            rag_mode=rag_mode,
            has_measured_evidence=has_measured_evidence,
            database_count=max(1, len(databases))
        )
        estimated_completion = datetime.utcnow() + timedelta(seconds=estimated_seconds)

        # Create job record
        job = AnalysisJob(
            id=job_id,
            user_id=session.get('user_id'),
            user_email=session.get('user_email') or data.get('user_email') or request.headers.get('X-KSites-User-Email'),
            organism=data.get('organism'),
            taxid=taxid or data.get('taxid'),
            go_term=data.get('go_term'),
            go_term_name=data.get('go_term_name'),
            max_genes=int(data.get('max_genes', 10)),
            max_pleiotropy=max(0, min(10, int(data.get('max_pleiotropy', 5)))),
            evidence_filter=data.get('evidence_filter', 'experimental'),
            predict_phenotypes=rag_mode != 'off',
            rag_mode=rag_mode,
            knockout_context=data.get('knockout_context') if data.get('knockout_context') in ('auto', 'cells', 'organism') else 'auto',
            selected_databases=json.dumps(data.get('databases', ['quickgo'])),
            status='queued',
            current_step='Queued',
            progress_percent=0,
            estimated_completion=estimated_completion
        )
        
        db.session.add(job)
        db.session.commit()
        
        # Submit to the analysis queue
        if not analysis_queue.submit(job_id):
            job.status = 'failed'
            job.current_step = 'Failed'
            job.error_message = 'The analysis queue is full. Please try again later.'
            db.session.commit()
            return jsonify({
                'success': False,
                'error': 'The analysis queue is full. Please try again later.'
            }), 503
        
        return jsonify({
            'success': True,
            'job_id': job_id,
            'status': 'queued',
            'estimated_completion': estimated_completion.isoformat(),
            'message': 'Analysis queued successfully'
        })
        
    except Exception as e:
        logger.error(f"Error starting analysis: {e}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


def update_job_progress(job_id: str, step: str, percent: int):
    """Update job progress"""
    with app.app_context():
        job = AnalysisJob.query.get(job_id)
        if job:
            job.current_step = step
            job.progress_percent = percent
            db.session.commit()


class AnalysisQueue:
    """Persistent-style worker queue backed by an in-memory bounded queue."""

    def __init__(self, max_workers: int = MAX_PARALLEL_JOBS, max_size: int = MAX_QUEUE_SIZE):
        self._queue: queue.Queue = queue.Queue(maxsize=max_size)
        self._workers: List[threading.Thread] = []
        for _ in range(max_workers):
            worker = threading.Thread(target=self._worker_loop, daemon=True)
            worker.start()
            self._workers.append(worker)

    def _worker_loop(self):
        while True:
            job_id = self._queue.get()
            if job_id is None:
                self._queue.task_done()
                break
            try:
                run_analysis_job(job_id)
            except Exception as e:
                logger.exception(f"Analysis worker crashed for job {job_id}: {e}")
            finally:
                self._queue.task_done()

    def submit(self, job_id: str) -> bool:
        """Add a job to the queue. Returns False when the queue is full."""
        try:
            self._queue.put(job_id, block=False)
            return True
        except queue.Full:
            return False

    def shutdown(self):
        for _ in self._workers:
            self._queue.put(None)
        for worker in self._workers:
            worker.join(timeout=5)


analysis_queue = AnalysisQueue(MAX_PARALLEL_JOBS, MAX_QUEUE_SIZE)


def run_analysis_job(job_id: str):
    """Worker entry point: mark job running and execute it."""
    with app.app_context():
        job = AnalysisJob.query.get(job_id)
        if not job:
            logger.error(f"Job {job_id} not found")
            return
        if job.status == 'queued':
            job.status = 'running'
            job.current_step = 'Resolving organism'
            job.progress_percent = 5
            db.session.commit()
        logger.info(f"Starting analysis job {job_id}")

    _execute_analysis_job(job_id)


def _execute_analysis_job(job_id: str):
    """Run the analysis job with progress tracking"""
    with app.app_context():
        job = AnalysisJob.query.get(job_id)
        if not job:
            logger.error(f"Job {job_id} not found")
            return

        try:
            # Status should already be running; ensure it is.
            if job.status != 'running':
                job.status = 'running'
                job.current_step = 'Resolving organism'
                job.progress_percent = 5
                db.session.commit()
            
            logger.info(f"Starting analysis job {job_id}")
            
            # Step 1: Resolve organism
            organism_info = resolve_organism(job.organism)
            taxid = organism_info['taxid']
            job.taxid = taxid
            job.current_step = 'Fetching genes from GO database'
            job.progress_percent = 15
            db.session.commit()
            
            # Step 2: Get genes for GO term
            genes = get_genes_for_go_term(job.go_term, taxid, evidence_filter=job.evidence_filter)
            job.total_genes_found = len(genes)
            db.session.commit()
            
            if len(genes) == 0:
                raise ValueError(f"No genes found for {job.go_term} in {job.organism}")
            
            # Check if requested max_genes exceeds available
            actual_max_genes = min(job.max_genes, len(genes))
            
            # Create results directory
            job_results_dir = RESULTS_DIR / job_id
            job_results_dir.mkdir(exist_ok=True)
            
            # Step 3: Run pipeline
            job.current_step = 'Running K-Sites pipeline'
            job.progress_percent = 30
            db.session.commit()
            
            # Progress: reading annotations 30-35%, scoring genes 35-60%, assessing genes 60-83%
            progress_ranges = {
                'Reading GO annotations': (30, 5),
                'Scoring genes': (35, 25),
                'Assessing genes': (60, 23),
                'RAG phenotype predictions': (60, 23),
            }
            last_reported = {'percent': job.progress_percent}

            def report_progress(stage, done, total):
                base, span = progress_ranges.get(stage, (30, 0))
                percent = int(base + span * (done / total if total else 1))
                job.current_step = f"{stage} ({done}/{total})"
                job.genes_processed = done
                if percent != last_reported['percent']:
                    job.progress_percent = percent
                    last_reported['percent'] = percent
                db.session.commit()

            def is_job_cancelled():
                with app.app_context():
                    refreshed = AnalysisJob.query.get(job_id)
                    return refreshed is not None and bool(refreshed.cancel_requested)

            pipeline_output = run_k_sites_pipeline(
                go_term=job.go_term,
                organism=job.organism,
                max_pleiotropy=job.max_pleiotropy,
                evidence_filter=job.evidence_filter,
                predict_phenotypes=job.predict_phenotypes,
                knockout_context=job.knockout_context or 'auto',
                databases=json.loads(job.selected_databases) if job.selected_databases else None,
                progress_callback=report_progress,
                rag_mode=job.selected_rag_mode(),
                go_term_name=job.go_term_name,
                is_cancelled=is_job_cancelled,
            )
            pipeline_output['potential_candidates'] = select_potential_candidates(pipeline_output.get('genes', []))
            
            # Update progress during pipeline
            job.current_step = 'Processing results'
            job.progress_percent = 83
            db.session.commit()
            
            # The report shows the safest genes first; the ones beyond the limit are listed as "not shown"
            if len(pipeline_output.get('genes', [])) > job.max_genes:
                hidden = pipeline_output['genes'][job.max_genes:]
                pipeline_output['genes'] = pipeline_output['genes'][:job.max_genes]
                for gene in hidden:
                    pipeline_output.setdefault('excluded_genes', []).append({
                        'symbol': gene['symbol'], 'description': gene.get('description', ''), 'reason': 'ranked',
                        'detail': f"Ranked below the {job.max_genes} genes shown "
                                  f"({gene['safety_recommendation']['safety_level'].replace('_', ' ')})",
                        'pleiotropy_score': gene.get('pleiotropy_score'), 'composite_score': gene.get('composite_score'),
                        'knockout_evidence': gene.get('knockout_evidence'),
                    })
            
            # Step 4: Generate outputs
            job.current_step = 'Generating reports'
            job.progress_percent = 85
            db.session.commit()
            
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            
            # HTML report
            html_path = job_results_dir / f"report_{timestamp}.html"
            generate_html_report(pipeline_output, str(html_path))
            
            # JSON results
            json_path = job_results_dir / f"results_{timestamp}.json"
            with open(json_path, 'w') as f:
                json.dump(pipeline_output, f, indent=2, default=str)
            
            # Lightweight summary for fast status checks
            statistics = pipeline_output.get('statistics', {})
            summary = {
                'total_genes_found': job.total_genes_found,
                'genes_processed': len(pipeline_output.get('genes', [])),
                'safety_distribution': statistics.get('by_safety_level', {}),
            }
            with open(job_results_dir / 'summary.json', 'w') as f:
                json.dump(summary, f)
            
            # Update job completion
            job.status = 'completed'
            job.current_step = 'Completed'
            job.progress_percent = 100
            job.genes_processed = len(pipeline_output.get('genes', []))
            job.results_path = str(job_results_dir)
            job.llm_api_key = None  # clear temporary key
            db.session.commit()
            
            logger.info(f"Analysis job {job_id} completed successfully")

        except JobCancelled:
            logger.info(f"Analysis job {job_id} cancelled by user")
            job.status = 'cancelled'
            job.current_step = 'Cancelled'
            job.error_message = 'Analysis cancelled by user.'
            job.progress_percent = 0
            job.llm_api_key = None  # clear temporary key
            db.session.commit()
            # Do not send failure email for user-initiated cancellations.

        except Exception as e:
            logger.error(f"Analysis job {job_id} failed: {e}")
            job.status = 'failed'
            job.current_step = 'Failed'
            job.error_message = str(e)
            job.llm_api_key = None  # clear temporary key
            db.session.commit()


# ============================================================================
# API Endpoints - Job Status & Results
# ============================================================================

@app.route('/api/jobs/<job_id>/status')
@login_required
def get_job_status(job_id):
    """Get job status"""
    job = AnalysisJob.query.get(job_id)
    if not job:
        return jsonify({'error': 'Job not found'}), 404
    
    data = job.to_dict()
    if job.status == 'completed' and job.results_path:
        try:
            results_dir = Path(job.results_path)
            summary_path = results_dir / 'summary.json'
            if summary_path.exists():
                with open(summary_path, 'r') as f:
                    summary = json.load(f)
                data['safety_distribution'] = summary.get('safety_distribution', {})
            else:
                # Fallback for jobs completed before summary.json was introduced
                json_files = list(results_dir.glob('results_*.json'))
                if json_files:
                    with open(json_files[0], 'r') as f:
                        results = json.load(f)
                    data['safety_distribution'] = (results.get('statistics', {}) or {}).get('by_safety_level', {})
        except Exception:
            pass
    return jsonify(data)


@app.route('/api/jobs')
@login_required
def list_all_jobs():
    """List all analysis jobs"""
    jobs = AnalysisJob.query.order_by(AnalysisJob.created_at.desc()).all()
    return jsonify({'jobs': [job.to_dict() for job in jobs]})


@app.route('/api/jobs/<job_id>', methods=['DELETE'])
@login_required
def delete_job(job_id):
    """Delete a job and its results"""
    job = AnalysisJob.query.get(job_id)
    if not job:
        return jsonify({'error': 'Job not found'}), 404
    
    # Remove results directory if it exists
    if job.results_path:
        try:
            results_dir = Path(job.results_path)
            if results_dir.exists():
                import shutil
                shutil.rmtree(results_dir)
        except Exception as e:
            logger.error(f"Error deleting results directory for job {job_id}: {e}")
    
    db.session.delete(job)
    db.session.commit()
    return jsonify({'success': True, 'message': 'Job deleted'})


@app.route('/api/jobs/<job_id>/cancel', methods=['POST'])
@login_required
def cancel_job(job_id):
    """Request cancellation of a pending or running analysis job."""
    job = AnalysisJob.query.get(job_id)
    if not job:
        return jsonify({'error': 'Job not found'}), 404
    if job.status not in ('pending', 'queued', 'running'):
        return jsonify({'error': f'Job is {job.status} and cannot be cancelled'}), 400

    job.cancel_requested = True
    if job.status == 'queued':
        # A queued job has not started yet; mark it cancelled immediately.
        job.status = 'cancelled'
        job.current_step = 'Cancelled'
        job.progress_percent = 0
    else:
        job.status = 'cancelling'
        job.current_step = 'Cancelling...'
    db.session.commit()
    return jsonify({'success': True, 'status': job.status, 'message': 'Cancellation requested'})


@app.route('/api/jobs/<job_id>/results')
@login_required
def get_job_results(job_id):
    """Get job results"""
    job = AnalysisJob.query.get(job_id)
    if not job:
        return jsonify({'error': 'Job not found'}), 404
    
    if job.status != 'completed':
        return jsonify({
            'status': job.status,
            'current_step': job.current_step,
            'progress_percent': job.progress_percent,
            'message': f'Results not available (status: {job.status})'
        })
    
    # Load results from JSON file
    try:
        results_dir = Path(job.results_path)
        json_files = list(results_dir.glob('results_*.json'))
        
        if json_files:
            with open(json_files[0], 'r') as f:
                results = json.load(f)
            return jsonify({
                'status': 'completed',
                'results': results
            })
        else:
            return jsonify({'error': 'Results file not found'}), 404
            
    except Exception as e:
        logger.error(f"Error loading results: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/jobs/<job_id>/download/<file_type>')
@login_required
def download_results(job_id, file_type):
    """Download result files"""
    job = AnalysisJob.query.get(job_id)
    if not job or job.status != 'completed':
        return jsonify({'error': 'Results not available'}), 404
    
    results_dir = Path(job.results_path)
    
    if file_type == 'html':
        files = list(results_dir.glob('report_*.html'))
        mime_type = 'text/html'
    elif file_type == 'json':
        files = list(results_dir.glob('results_*.json'))
        mime_type = 'application/json'
    elif file_type == 'csv':
        files = list(results_dir.glob('report_*_comprehensive.csv'))
        mime_type = 'text/csv'
    elif file_type == 'summary':
        files = list(results_dir.glob('report_*_gene_summary.csv'))
        mime_type = 'text/csv'
    elif file_type == 'xlsx':
        files = list(results_dir.glob('report_*_comprehensive.xlsx'))
        mime_type = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    else:
        return jsonify({'error': 'Invalid file type'}), 400
    
    if files:
        return send_file(files[0], mimetype=mime_type, as_attachment=True)
    else:
        return jsonify({'error': 'File not found'}), 404


# ============================================================================
# Error Handlers
# ============================================================================

@app.errorhandler(404)
def not_found(error):
    return jsonify({'error': 'Not found'}), 404


@app.errorhandler(500)
def internal_error(error):
    db.session.rollback()
    return jsonify({'error': 'Internal server error'}), 500


# ============================================================================
# Main Entry Point
# ============================================================================

if __name__ == '__main__':
    print("=" * 70)
    print("K-Sites Web Application - Suite for Knock-out/down Studies")
    print("=" * 70)
    print(f"Results directory: {RESULTS_DIR}")
    print(f"Database: {app.config['SQLALCHEMY_DATABASE_URI']}")
    print("=" * 70)
    print(f"Starting server on http://127.0.0.1:{os.environ.get('PORT', 5000)}")
    print(f"Help documentation at: http://127.0.0.1:{os.environ.get('PORT', 5000)}/help")
    print("=" * 70)

    # Fail fast if measured knockout evidence is required but not available.
    # Local development can switch it off with KSITES_EVIDENCE_URL=off.
    try:
        provider_check = default_provider()
        if provider_check is None:
            logger.warning("Running without measured knockout evidence (KSITES_EVIDENCE_URL=off).")
        else:
            logger.info("Measured knockout evidence loaded: version %s", provider_check.index.get('built'))
    except Exception as error:
        logger.error("Cannot start: measured knockout evidence is not available: %s", error)
        sys.exit(1)

    port = int(os.environ.get('PORT', 5000))
    host = os.environ.get('HOST', '0.0.0.0')
    app.run(host=host, port=port, debug=not HOSTED_MODE)
