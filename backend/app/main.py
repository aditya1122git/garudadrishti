import asyncio
import csv
import io
import logging
import re
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import timedelta, date
from zoneinfo import ZoneInfo
import bcrypt
import httpx
import jwt
from bson import ObjectId
from pymongo import UpdateOne
from pymongo.errors import DuplicateKeyError
from beanie import init_beanie
from motor.motor_asyncio import AsyncIOMotorClient
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, Depends, HTTPException, Query, Request, File, Form, UploadFile
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from pydantic import BaseModel, Field
from typing import Literal
from .config import (config, APIFY_SYNC_INTERVAL_HOURS, DEFAULT_AUTOMATION_START_HOUR,
                     DEFAULT_AUTOMATION_END_HOUR, DEFAULT_AUTOMATION_START_MINUTE,
                     DEFAULT_AUTOMATION_END_MINUTE)
from .connectors import _author_name, NEWS_CHANNELS, canonical_news_source
from .sentiment import classifier_status, correction_text_key
from .models import DOCUMENTS, now, Platform, Label
from .services import (POST_SCOPE, KEYWORDS, DEFAULT_KEYWORD_VARIANTS, DEFAULT_X_USERNAMES,
                       MONITORING_PROJECTS, DEFAULT_MONITORING_PROJECT, PLATFORMS,
                       TRACKING_SCOPE_VERSION, YOUTUBE_CONTENT_SCOPE,
                       YOUTUBE_SEARCH_STRATEGY, analytics_platforms, today, bounds, settings, encrypt,
                       reporting_day, reporting_days, audit, statuses, seed, sync, scheduled_sync, sync_running)
from .reporting import build_sentiment_pdf
from .content_ai import ContentAI
from .services import _text_for_classification, rollup

logger = logging.getLogger(__name__)
_content_ai = None


def content_ai():
    global _content_ai
    if _content_ai is None:
        _content_ai = ContentAI(config())
    return _content_ai

TOPIC_RULES = (
    ('Samrat Choudhary', r'samrat\s*(?:choudhary|chaudhary)|सम्राट\s*चौधरी'),
    ('Bihar Government', r'bihar\s*(?:government|govt)|government\s+of\s+bihar|बिहार\s*सरकार'),
    ('Bihar BJP', r'bihar\s*bjp|bjp\s*bihar|bjp4bihar|बिहार\s*भाजपा|भाजपा\s*बिहार'),
    ('Elections', r'\belections?\b|\bchunav\b|चुनाव|मतदान'),
    ('Jobs & Employment', r'\bjobs?\b|employment|बेरोजगार|रोजगार|नौकरी'),
    ('Education', r'education|school|college|शिक्षा|विद्यालय|स्कूल'),
    ('Law & Order', r'law\s*(?:and|&)\s*order|crime|police|अपराध|पुलिस|कानून\s*व्यवस्था'),
    ('Flood & Weather', r'flood|weather|rain|बाढ़|बारिश|मौसम'),
    ('Roads & Transport', r'roads?|transport|traffic|सड़क|यातायात|परिवहन'),
    ('Health', r'health|hospital|doctor|स्वास्थ्य|अस्पताल|डॉक्टर'),
    ('Development', r'development|infrastructure|विकास|बुनियादी\s*ढांचा'),
    ('Patna', r'\bpatna\b|पटना'),
)
TOPIC_STOP_HASHTAGS = {
    'bihar', 'biharnews', 'news', 'viral', 'trending', 'shorts', 'india',
    'बिहार', 'बिहारन्यूज', 'न्यूज',
}
def project_content_clause(project_id):
    if project_id == 'all':
        return None
    keywords = MONITORING_PROJECTS.get(project_id, {}).get('keywords', [])
    if not keywords:
        return None
    # Generated project queries contain Boolean discovery syntax such as
    # "Patna AND Police" which never appears literally in a post. Project
    # display filtering is entity/location based, so retain the left entity.
    terms = {}
    for keyword in keywords:
        entity = re.split(r'\s+AND\s+', str(keyword), maxsplit=1, flags=re.I)[0].strip()
        if entity:
            terms.setdefault(entity.casefold(), entity)
    pattern = '|'.join(re.escape(term) for term in sorted(terms.values(), key=len, reverse=True))
    return {'content': {'$regex': pattern, '$options': 'i'}} if pattern else None


async def project_rollup_rows(database, start_day, end_day, selected_platforms, project_id):
    """Calculate project-filtered daily sentiment from stored classified posts."""
    query = {
        **POST_SCOPE,
        'published_day': {'$in': reporting_days(start_day, end_day)},
        'platform': {'$in': selected_platforms},
        'demo': config().seed_mock_data,
        'sentiment.label': {'$in': ['positive', 'negative', 'neutral', 'mixed']},
    }
    project_clause = project_content_clause(project_id)
    if project_clause:
        query = {'$and': [query, project_clause]}
    grouped = defaultdict(lambda: dict(
        positive_count=0, negative_count=0, neutral_count=0,
        mixed_count=0, total_count=0,
    ))
    timezone = ZoneInfo(config().reporting_timezone)
    async for row in database.posts.find(query, {
        'published_at': 1, 'published_day': 1, 'platform': 1, 'sentiment.label': 1,
    }):
        published = row.get('published_at')
        label = (row.get('sentiment') or {}).get('label')
        platform = row.get('platform')
        if not published or label not in {'positive', 'negative', 'neutral', 'mixed'} or not platform:
            continue
        local_day = row.get('published_day') or published.astimezone(timezone).date().isoformat()
        values = grouped[(local_day, platform)]
        values[f'{label}_count'] += 1
        values['total_count'] += 1
    return [
        dict(date=day_value, platform=platform, **values,
             negativity_index=round(values['negative_count'] / values['total_count'] * 100, 1)
             if values['total_count'] else 0)
        for (day_value, platform), values in grouped.items()
    ]


def conversation_topics(text):
    topics = {label for label, pattern in TOPIC_RULES if re.search(pattern, text, re.I)}
    for hashtag in re.findall(r'#([A-Za-z0-9_\u0900-\u097f]+)', text):
        normalized = hashtag.casefold().replace('_', '')
        if normalized not in TOPIC_STOP_HASHTAGS and len(normalized) >= 3:
            topics.add('#' + hashtag.replace('_', ' '))
    return sorted(topics or {'Other'}, key=lambda topic: (topic.casefold(), topic))[:6]


async def conversation_insights(database, start, end, selected_platforms, project_id):
    """Build deterministic topic and X-author summaries from stored posts."""
    sentiment_keys = ('positive', 'negative', 'neutral', 'mixed')
    topic_stats = defaultdict(lambda: {**{f'{label}_count': 0 for label in sentiment_keys}, 'count': 0})
    topic_query = {
        **POST_SCOPE,
        'published_day': reporting_day(start),
        'platform': {'$in': selected_platforms},
        'demo': config().seed_mock_data,
        'sentiment.label': {'$in': list(sentiment_keys)},
    }
    project_clause = project_content_clause(project_id)
    if project_clause:
        topic_query = {'$and': [topic_query, project_clause]}
    async for row in database.posts.find(topic_query, {'content': 1, 'sentiment.label': 1}):
        text = str(row.get('content') or '')
        label = (row.get('sentiment') or {}).get('label')
        for topic in conversation_topics(text):
            topic_stats[topic]['count'] += 1
            if label in sentiment_keys:
                topic_stats[topic][f'{label}_count'] += 1
    ranked_topics = sorted(
        ((topic, values) for topic, values in topic_stats.items() if topic != 'Other'),
        key=lambda item: (-item[1]['count'], item[0].casefold()),
    )
    top_topics = [{'topic': topic, **values} for topic, values in ranked_topics[:5]]
    if 'Other' in topic_stats:
        top_topics.append({'topic': 'Other', **topic_stats['Other']})

    voice_stats = defaultdict(lambda: {
        **{f'{label}_count': 0 for label in sentiment_keys},
        'post_count': 0, 'engagement': 0, 'author': '', 'username': '', 'avatar_url': '',
    })
    voice_query = {
        **POST_SCOPE, 'platform': 'x',
        'published_at': {'$gte': start, '$lt': end},
        'demo': config().seed_mock_data,
    }
    if project_clause:
        voice_query = {'$and': [voice_query, project_clause]}
    async for row in database.posts.find(
            voice_query, {'author': 1, 'author_handle': 1, 'author_avatar_url': 1,
                          'sentiment.label': 1, 'engagement_score': 1}):
        author = str(row.get('author') or 'Unknown').strip()
        username = str(row.get('author_handle') or '').strip().lstrip('@')
        key = (username or author).casefold()
        voice = voice_stats[key]
        voice['author'], voice['username'] = author, username
        avatar_url = str(row.get('author_avatar_url') or '')
        if avatar_url.startswith(('https://', 'http://')):
            voice['avatar_url'] = avatar_url
        voice['post_count'] += 1
        voice['engagement'] += int(row.get('engagement_score') or 0)
        label = (row.get('sentiment') or {}).get('label')
        if label in sentiment_keys:
            voice[f'{label}_count'] += 1
    top_voices = sorted(
        voice_stats.values(), key=lambda voice: (-voice['post_count'], -voice['engagement'], voice['author'].casefold())
    )[:5]
    return top_topics, top_voices


async def background_manual_sync(database, client):
    """Keep the HTTP request fast while the existing sync lock prevents overlap."""
    try:
        await sync(database, client)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception('Manual background sync failed')


def configure_automation_jobs(scheduler, database, client, start_hour: int, end_hour: int,
                              start_minute: int = 0, end_minute: int = 0):
    """Replace automation jobs using the administrator's active-hour window."""
    job_ids = ('all-sources-4h', 'all-sources-3h',
               'youtube-news-quarter-hour', 'youtube-news-full-hour',
               'youtube-news-window', 'youtube-news-window-start',
               'youtube-news-window-middle', 'youtube-news-window-end')
    for job_id in job_ids:
        if scheduler.get_job(job_id):
            scheduler.remove_job(job_id)
    start_total = start_hour * 60 + start_minute
    end_total = end_hour * 60 + end_minute
    social_totals = list(range(start_total, end_total + 1, APIFY_SYNC_INTERVAL_HOURS * 60))
    social_hours = [value // 60 for value in social_totals]
    common = dict(max_instances=1, coalesce=True, misfire_grace_time=300)
    # Social sources run every three hours from the administrator's exact start time.
    scheduler.add_job(
        scheduled_sync, 'cron', hour=','.join(map(str, social_hours)), minute=start_minute,
        args=[database, client, ['facebook', 'instagram', 'x', 'reddit']],
        id='all-sources-3h', **common,
    )
    # YouTube/news retain a 15-minute cadence anchored to the exact selected
    # start minute. Split boundary hours so the scheduler never advertises a
    # run that the service-level window would immediately reject.
    cadence_minutes = sorted({(start_minute + offset) % 60 for offset in range(0, 60, 15)})

    def add_frequent_job(job_id, hours, minutes):
        if not hours or not minutes:
            return
        scheduler.add_job(
            scheduled_sync, 'cron',
            hour=','.join(map(str, hours)), minute=','.join(map(str, minutes)),
            args=[database, client, ['youtube', 'news']], id=job_id, **common,
        )

    if start_hour == end_hour:
        add_frequent_job(
            'youtube-news-window', [start_hour],
            [minute for minute in cadence_minutes if start_minute <= minute <= end_minute],
        )
    else:
        add_frequent_job(
            'youtube-news-window-start', [start_hour],
            [minute for minute in cadence_minutes if minute >= start_minute],
        )
        add_frequent_job(
            'youtube-news-window-middle', list(range(start_hour + 1, end_hour)),
            cadence_minutes,
        )
        add_frequent_job(
            'youtube-news-window-end', [end_hour],
            [minute for minute in cadence_minutes if minute <= end_minute],
        )


def automation_schedule():
    """Expose the scheduler's real next run times for dashboard countdowns."""
    scheduler = getattr(app.state, 'scheduler', None)
    if not scheduler or not config().scheduler_enabled:
        return {'enabled': False, 'frequent': None, 'social': None}

    def next_time(*job_ids):
        times = []
        for job_id in job_ids:
            job = scheduler.get_job(job_id)
            if job and job.next_run_time:
                times.append(job.next_run_time)
        return min(times).isoformat() if times else None

    return {
        'enabled': True,
        'frequent': {
            'label': 'YouTube + News', 'interval_seconds': 15 * 60,
            'next_run_at': next_time(
                'youtube-news-window', 'youtube-news-window-start',
                'youtube-news-window-middle', 'youtube-news-window-end',
            ),
        },
        'social': {
            'label': 'Facebook + Instagram + X + Reddit',
            'interval_seconds': APIFY_SYNC_INTERVAL_HOURS * 60 * 60,
            'next_run_at': next_time('all-sources-3h'),
        },
    }


@asynccontextmanager
async def lifespan(app):
    c = config()
    if c.demo_in_memory:
        from mongomock_motor import AsyncMongoMockClient
        mongo = AsyncMongoMockClient(tz_aware=True)
    else:
        mongo = AsyncIOMotorClient(c.mongodb_uri, tz_aware=True, serverSelectionTimeoutMS=10000)
    # Separate demo database prevents fixture contamination of live collections.
    db = mongo[c.mongodb_database + ('_demo' if c.seed_mock_data else '')]
    if c.demo_in_memory:
        # Build disposable fixtures before mongomock indexes to avoid quadratic insert checks.
        await seed(db)
    await init_beanie(database=db, document_models=DOCUMENTS)
    app.state.db = db
    app.state.http = httpx.AsyncClient(timeout=30, follow_redirects=False)
    app.state.manual_sync_task = None
    if c.bootstrap_email:
        if not await db.users.find_one({'email': c.bootstrap_email}):
            hashed = await asyncio.to_thread(bcrypt.hashpw, c.bootstrap_password.encode(), bcrypt.gensalt())
            await db.users.insert_one(dict(name='Administrator', email=c.bootstrap_email,
                                           hashed_password=hashed.decode(), role='admin'))
    elif not await db.users.find_one({}):
        raise RuntimeError('No users exist. Set BOOTSTRAP_EMAIL and BOOTSTRAP_PASSWORD for the first startup only.')
    for term in dict.fromkeys(KEYWORDS + DEFAULT_KEYWORD_VARIANTS):
        await db.tracked_keywords.update_one({'keyword': term}, {'$setOnInsert': {'keyword': term, 'is_active': True}}, upsert=True)
    await db.settings.update_one({'_id': 'main'}, {
        '$set': {'threshold': 500},
        '$setOnInsert': {
            'automation_start_hour': DEFAULT_AUTOMATION_START_HOUR,
            'automation_end_hour': DEFAULT_AUTOMATION_END_HOUR,
            'automation_start_minute': DEFAULT_AUTOMATION_START_MINUTE,
            'automation_end_minute': DEFAULT_AUTOMATION_END_MINUTE,
        },
        '$unset': {'email': '', 'email_enabled': '', 'webhook_enabled': '', 'webhook_secret': ''},
    }, upsert=True)
    day_schema = await db.settings.find_one({'_id': 'main'}, {'published_day_schema_version': 1}) or {}
    if day_schema.get('published_day_schema_version') != 1:
        operations = []
        async for stored in db.posts.find({}, {'published_at': 1, 'published_day': 1}):
            published = stored.get('published_at')
            if not published:
                continue
            day_value = reporting_day(published)
            if stored.get('published_day') == day_value:
                continue
            operations.append(UpdateOne({'_id': stored['_id']}, {'$set': {'published_day': day_value}}))
            if len(operations) >= 500:
                await db.posts.bulk_write(operations, ordered=False)
                operations = []
        if operations:
            await db.posts.bulk_write(operations, ordered=False)
        await db.settings.update_one({'_id': 'main'}, {
            '$set': {'published_day_schema_version': 1},
        })
    watchlist_settings = await db.settings.find_one({'_id': 'main'}) or {}
    if watchlist_settings.get('active_project') not in MONITORING_PROJECTS:
        await db.settings.update_one({'_id': 'main'}, {
            '$set': {'active_project': DEFAULT_MONITORING_PROJECT},
        })
    if watchlist_settings.get('x_watchlist_defaults_version') != 'bihar-voices-v1':
        existing_usernames = watchlist_settings.get('x_usernames', [])
        merged_usernames = list(dict.fromkeys([*DEFAULT_X_USERNAMES, *existing_usernames]))
        await db.settings.update_one({'_id': 'main'}, {'$set': {
            'x_usernames': merged_usernames,
            'x_watchlist_defaults_version': 'bihar-voices-v1',
        }})
    # Backfill the defaults for databases created before editable scheduling;
    # later startups preserve the administrator's saved values.
    await db.settings.update_one(
        {'_id': 'main', 'automation_start_hour': {'$exists': False}},
        {'$set': {'automation_start_hour': DEFAULT_AUTOMATION_START_HOUR}},
    )
    await db.settings.update_one(
        {'_id': 'main', 'automation_end_hour': {'$exists': False}},
        {'$set': {'automation_end_hour': DEFAULT_AUTOMATION_END_HOUR}},
    )
    await db.settings.update_one(
        {'_id': 'main', 'automation_start_minute': {'$exists': False}},
        {'$set': {'automation_start_minute': DEFAULT_AUTOMATION_START_MINUTE}},
    )
    await db.settings.update_one(
        {'_id': 'main', 'automation_end_minute': {'$exists': False}},
        {'$set': {'automation_end_minute': DEFAULT_AUTOMATION_END_MINUTE}},
    )
    # Repair historical Facebook rows created when an Actor serialized its
    # author object into a string. This keeps the UI and exports readable.
    async for stored in db.posts.find({'platform': 'facebook', 'author': {'$regex': r'^\s*\{'}}, {'author': 1}):
        cleaned_author = _author_name(stored.get('author'))
        if cleaned_author != stored.get('author'):
            await db.posts.update_one({'_id': stored['_id']}, {'$set': {'author': cleaned_author}})
    # Existing YouTube rows can recover their preview from the stable video id
    # without another quota-bearing API request.
    await db.posts.update_many({
        'platform': 'youtube',
        '$or': [{'thumbnail_url': {'$exists': False}}, {'thumbnail_url': ''}],
    }, [{'$set': {
        'thumbnail_url': {'$concat': ['https://i.ytimg.com/vi/', '$external_id', '/hqdefault.jpg']},
        'media_type': 'video',
    }}])
    if c.youtube_api_key and not c.seed_mock_data and 'youtube' in c.enabled_platforms.split(','):
        # YOUTUBE_API_KEY is the source of truth. Using $setOnInsert here left a
        # stale encrypted key in MongoDB whenever an operator rotated the key in
        # .env, while the UI continued to report the old credential's failure.
        await db.platform_credentials.update_one({'platform': 'youtube'}, {
            '$set': dict(platform='youtube', mode='official',
                         encrypted_api_key=encrypt({
                             'api_key': c.youtube_api_key,
                             'backup_api_key': c.youtube_backup_api_key,
                         })),
            '$setOnInsert': dict(status='pending', last_synced_at=None),
        }, upsert=True)
    social_token_changed = False
    for p in ['facebook', 'instagram', 'x', 'reddit']:
        if (c.apify_api_token.strip() and not c.seed_mock_data
                and p in c.enabled_platforms.split(',')):
            existing = await db.platform_credentials.find_one({'platform': p})
            try:
                previous_token = decrypt(existing['encrypted_api_key']).get('api_key', '') if existing else ''
            except Exception:
                previous_token = ''
            token_changed = previous_token != c.apify_api_token.strip()
            social_token_changed = social_token_changed or token_changed
            set_fields = dict(platform=p, mode='apify', encrypted_api_key=encrypt({
                'api_key': c.apify_api_token.strip(),
            }))
            if token_changed:
                set_fields.update(status='pending', error=None)
            insert_fields = {'last_synced_at': None}
            if not token_changed:
                insert_fields['status'] = 'pending'
            await db.platform_credentials.update_one({'platform': p}, {
                '$set': set_fields,
                '$setOnInsert': insert_fields,
                '$unset': {'last_provider': '', 'fallback_reason': '',
                           **({'last_attempt_at': ''} if token_changed else {})},
            }, upsert=True)
        elif not c.seed_mock_data:
            await db.platform_credentials.delete_one({'platform': p})
    if not c.seed_mock_data:
        # The campaign itself did not change when media extraction was removed,
        # so preserve existing ingestion cursors instead of triggering a costly
        # all-platform historical backfill.
        await db.platform_credentials.update_many(
            {'tracking_scope_version': 'samrat-bihar-bjp-government-v3-media'},
            {'$set': {'tracking_scope_version': TRACKING_SCOPE_VERSION}},
        )
    if not c.seed_mock_data and 'news' in c.enabled_platforms.split(','):
        # News is always credential-free Google RSS. Repair any stale
        # credential/error left by older deployments before the next run.
        await db.platform_credentials.update_one({'platform': 'news'}, {'$set': dict(
            platform='news', mode='official', encrypted_api_key=encrypt({}), status='pending',
            error=None,
        ), '$unset': {'last_attempt_at': ''}}, upsert=True)
        # The previous channel-name query was not a real publisher filter and
        # could repeatedly store zero rows. Give the corrected entity-query
        # strategy one bounded backfill, including on existing deployments.
        await db.platform_credentials.update_one({
            'platform': 'news', 'search_strategy': {'$ne': 'entity-rss-v3'},
        }, {'$set': {'last_synced_at': None, 'status': 'pending'},
            '$unset': {'last_attempt_at': ''}})
    if not c.seed_mock_data and 'youtube' in c.enabled_platforms.split(','):
        # One-time scope upgrade: refresh the last day using complete video snippets.
        await db.platform_credentials.update_one({'platform': 'youtube',
            'content_scope': {'$ne': YOUTUBE_CONTENT_SCOPE}},
            {'$set': {'content_scope': YOUTUBE_CONTENT_SCOPE, 'last_synced_at': None,
                      'status': 'pending'}, '$unset': {'last_attempt_at': ''}})
        await db.platform_credentials.update_one({'platform': 'youtube',
            'search_strategy': {'$ne': YOUTUBE_SEARCH_STRATEGY}},
            {'$set': {'status': 'pending'}, '$unset': {'last_attempt_at': ''}})
    # Classified posts are immutable during normal startup and ingestion. Model
    # upgrades must use an explicit maintenance migration; silently clearing
    # sentiment here caused historical posts to join the new-post queue again.
    if c.seed_mock_data:
        await seed(db)
        await sync(db, app.state.http)
    scheduler = AsyncIOScheduler(timezone=c.reporting_timezone)
    app.state.scheduler = scheduler
    if c.scheduler_enabled:
        prefs = await settings(db)
        configure_automation_jobs(
            scheduler, db, app.state.http,
            prefs.get('automation_start_hour', DEFAULT_AUTOMATION_START_HOUR),
            prefs.get('automation_end_hour', DEFAULT_AUTOMATION_END_HOUR),
            prefs.get('automation_start_minute', DEFAULT_AUTOMATION_START_MINUTE),
            prefs.get('automation_end_minute', DEFAULT_AUTOMATION_END_MINUTE),
        )
        scheduler.start()
        if social_token_changed:
            social_platforms = [p for p in ['facebook', 'instagram', 'x', 'reddit']
                                if p in c.enabled_platforms.split(',')]
            app.state.manual_sync_task = asyncio.create_task(
                sync(db, app.state.http, platforms=social_platforms),
            )
    yield
    if scheduler.running:
        scheduler.shutdown(wait=False)
    manual_sync_task = getattr(app.state, 'manual_sync_task', None)
    if manual_sync_task and not manual_sync_task.done():
        manual_sync_task.cancel()
        await asyncio.gather(manual_sync_task, return_exceptions=True)
    await app.state.http.aclose()
    mongo.close()


app = FastAPI(title='JanNetra', version='1.0.0', lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=config().allowed_origins.split(','), allow_methods=['GET', 'POST', 'PUT', 'DELETE'],
                   allow_headers=['Authorization', 'Content-Type'])
oauth = OAuth2PasswordBearer(tokenUrl='/api/auth/token')

@app.middleware('http')
async def headers(request, call_next):
    response = await call_next(request)
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Referrer-Policy'] = 'no-referrer'
    response.headers['X-Frame-Options'] = 'DENY'
    return response

def db():
    return app.state.db

async def current_user(token: str = Depends(oauth)):
    try:
        claims = jwt.decode(token, config().jwt_secret, algorithms=['HS256'], audience='jannetra', issuer='jannetra')
        user = await db().users.find_one({'_id': ObjectId(claims['sub'])})
        if not user:
            raise ValueError()
        return user
    except (jwt.PyJWTError, ValueError, KeyError):
        raise HTTPException(401, 'Invalid or expired session', headers={'WWW-Authenticate': 'Bearer'})

async def admin(user=Depends(current_user)):
    if user['role'] != 'admin':
        raise HTTPException(403, 'Administrator access required')
    return user

def serialize(value):
    if isinstance(value, list):
        return [serialize(v) for v in value]
    if isinstance(value, dict):
        return {k: serialize(v) for k, v in value.items()}
    return str(value) if isinstance(value, ObjectId) else value

@app.get('/api/health')
async def health():
    await db().command('ping')
    return {'status': 'ok', 'demo': config().seed_mock_data}

@app.get('/api/auth/mode')
async def mode():
    return {'demo': config().seed_mock_data}

@app.post('/api/auth/token')
async def login(request: Request, form: OAuth2PasswordRequestForm = Depends()):
    # Shared DB buckets survive restarts. Bound both account and client attempts.
    minute = now().strftime('%Y%m%d%H%M')
    for identity in [f'ip:{request.client.host}', f'account:{form.username.lower()}']:
        key = identity + ':' + minute
        from pymongo import ReturnDocument
        bucket = await db().login_limits.find_one_and_update({'_id': key}, {'$inc': {'count': 1}, '$set': {'expires_at': now() + timedelta(minutes=2)}},
            upsert=True, return_document=ReturnDocument.AFTER)
        if bucket['count'] > 10:
            raise HTTPException(429, 'Too many login attempts. Try again in a minute.')
    await db().login_limits.create_index('expires_at', expireAfterSeconds=0)
    user = await db().users.find_one({'email': form.username.lower()})
    valid = user and len(form.password.encode()) <= 72 and await asyncio.to_thread(bcrypt.checkpw, form.password.encode(), user['hashed_password'].encode())
    if not valid:
        raise HTTPException(401, 'Invalid email or password')
    token = jwt.encode({'sub': str(user['_id']), 'exp': now() + timedelta(minutes=60), 'iat': now(), 'aud': 'jannetra', 'iss': 'jannetra'},
                       config().jwt_secret, algorithm='HS256')
    await audit(db(), user, 'login')
    return {'access_token': token, 'token_type': 'bearer', 'role': user['role'],
            'name': user.get('name') or 'Administrator', 'email': user['email']}

@app.get('/api/overview')
async def overview(platform: Platform | None = None, day: date | None = None, user=Depends(current_user)):
    sources = await statuses(db())
    included = analytics_platforms()
    selected = [platform] if platform in included else included if platform is None else []
    current_day = today()
    selected_day = day.isoformat() if day else current_day
    prefs = await settings(db())
    active_project = prefs.get('active_project', DEFAULT_MONITORING_PROJECT)
    trend_start = (date.fromisoformat(current_day) - timedelta(days=29)).isoformat()
    rows = await project_rollup_rows(db(), trend_start, current_day, selected, active_project)
    grouped = {}
    for r in rows:
        out = grouped.setdefault(r['date'], dict(date=r['date'], positive_count=0, negative_count=0, neutral_count=0, mixed_count=0, total_count=0))
        for k in ['positive_count', 'negative_count', 'neutral_count', 'mixed_count', 'total_count']:
            out[k] += r.get(k, 0)
    for v in grouped.values():
        v['negativity_index'] = round(v['negative_count'] / v['total_count'] * 100, 1) if v['total_count'] else 0
    selected_rows = [row for row in rows if row['date'] == selected_day]
    if selected_day < trend_start or selected_day > current_day:
        selected_rows = await project_rollup_rows(
            db(), selected_day, selected_day, selected, active_project,
        )
    selected_summary = None
    if selected_rows:
        selected_summary = dict(date=selected_day, positive_count=0, negative_count=0,
                                neutral_count=0, mixed_count=0, total_count=0)
        for row in selected_rows:
            for key in ['positive_count', 'negative_count', 'neutral_count', 'mixed_count', 'total_count']:
                selected_summary[key] += row.get(key, 0)
        selected_summary['negativity_index'] = round(
            selected_summary['negative_count'] / selected_summary['total_count'] * 100, 1
        ) if selected_summary['total_count'] else 0
    pending = await db().posts.count_documents({
        **POST_SCOPE, 'sentiment': None, 'platform': {'$in': selected},
        'demo': config().seed_mock_data,
        'classification_status': {'$ne': 'excluded_no_text'},
    })
    await audit(db(), user, 'view.overview', {'platform': platform})
    manual_sync_task = getattr(app.state, 'manual_sync_task', None)
    is_syncing = sync_running() or bool(manual_sync_task and not manual_sync_task.done())
    platform_totals = selected_rows
    selected_start, selected_end = bounds(selected_day)
    top_topics, top_x_voices = await conversation_insights(
        db(), selected_start, selected_end, selected, active_project,
    )
    news_sentiments = {
        channel: {'positive_count': 0, 'negative_count': 0}
        for channel in NEWS_CHANNELS
    }
    news_query = {
        **POST_SCOPE,
        'platform': 'news',
        'published_day': selected_day,
        'demo': config().seed_mock_data,
    }
    project_clause = project_content_clause(active_project)
    if project_clause:
        news_query = {'$and': [news_query, project_clause]}
    async for news_post in db().posts.find(news_query, {'author': 1, 'sentiment.label': 1}):
        channel = canonical_news_source(news_post.get('author'))
        label = (news_post.get('sentiment') or {}).get('label')
        if channel and label in {'positive', 'negative'}:
            news_sentiments[channel][f'{label}_count'] += 1
    historical_counts = {channel: 0 for channel in NEWS_CHANNELS}
    historical_news = await db().posts.aggregate([
        {'$match': {**POST_SCOPE, 'platform': 'news', 'demo': config().seed_mock_data}},
        {'$group': {'_id': '$author', 'count': {'$sum': 1}}},
    ]).to_list(None)
    for row in historical_news:
        channel = canonical_news_source(row.get('_id'))
        if channel:
            historical_counts[channel] += row.get('count', 0)
    configured_order = {channel: index for index, channel in enumerate(NEWS_CHANNELS)}
    top_channels = sorted(
        NEWS_CHANNELS,
        key=lambda channel: (-historical_counts[channel], configured_order[channel]),
    )[:10]
    active_selected_channels = sorted(
        NEWS_CHANNELS,
        key=lambda channel: (
            -(news_sentiments[channel]['positive_count'] + news_sentiments[channel]['negative_count']),
            -historical_counts[channel],
            configured_order[channel],
        ),
    )
    active_selected_channels = [
        channel for channel in active_selected_channels
        if news_sentiments[channel]['positive_count'] + news_sentiments[channel]['negative_count'] > 0
    ]
    remaining_channels = top_channels + [channel for channel in NEWS_CHANNELS if channel not in top_channels]
    ordered_channels = active_selected_channels + [
        channel for channel in remaining_channels if channel not in active_selected_channels
    ]
    return serialize(dict(demo=config().seed_mock_data, date=current_day, selected_date=selected_day,
        timezone=config().reporting_timezone, sources=sources, today=grouped.get(current_day),
        selected=selected_summary, trend=sorted(grouped.values(), key=lambda x: x['date']),
        platform_totals=platform_totals,
        news_channel_totals=[{
            'channel': channel,
            **news_sentiments[channel],
            'historical_count': historical_counts[channel],
            'historical_top_ten': channel in top_channels,
        } for channel in ordered_channels],
        top_topics=top_topics,
        top_x_voices=top_x_voices,
        active_project=active_project,
        monitoring_projects=[
            {'id': project_id, 'label': project['label'], 'keywords': project['keywords']}
            for project_id, project in MONITORING_PROJECTS.items()
        ],
        pending=pending, threshold=prefs['threshold'],
        sync_running=is_syncing,
        schedule=automation_schedule(),
        classifier=classifier_status(),
        partial=pending > 0 or any(s['status'] in ['unavailable', 'pending'] for s in sources if s['platform'] in selected),
        alerts=await db().alerts.find({'resolved': False, 'content_scope': YOUTUBE_CONTENT_SCOPE}).sort('date', -1).limit(30).to_list(30)))

@app.get('/api/posts')
async def posts(q: str = Query('', max_length=200), platform: Platform | None = None, sentiment: Label | None = None,
                day: date | None = None, sort: Literal['recency', 'engagement'] = 'recency',
                page: int = Query(1, ge=1, le=10000), page_size: int = Query(20, ge=1, le=50),
                topic: str = Query('', max_length=10000), user=Depends(current_user)):
    included = analytics_platforms()
    query = {**POST_SCOPE, 'platform': platform if platform in included else {'$in': included if platform is None else []}, 'demo': config().seed_mock_data}
    if q:
        # Escaped substring supports Hindi and English consistently; text index remains available for analytical queries.
        query['content'] = {'$regex': re.escape(q), '$options': 'i'}
    prefs = await settings(db())
    project_clause = project_content_clause(
        prefs.get('active_project', DEFAULT_MONITORING_PROJECT),
    )
    if project_clause:
        query = {'$and': [query, project_clause]}
    if sentiment:
        query['sentiment.label'] = sentiment
    if day:
        query['published_day'] = day.isoformat()
    if topic:
        query['published_day'] = day.isoformat() if day else today()
        if not sentiment:
            query['sentiment.label'] = {'$in': ['positive', 'negative', 'neutral', 'mixed']}
        matching = [
            row['_id'] async for row in db().posts.find(query, {'content': 1})
            if topic in conversation_topics(str(row.get('content') or ''))
        ]
        query['_id'] = {'$in': matching}
    rows = await db().posts.find(query, {'ai_summary': 0}).sort([('engagement_score' if sort == 'engagement' else 'published_at', -1), ('_id', -1)]).skip((page - 1) * page_size).limit(page_size).to_list(page_size)
    await audit(db(), user, 'view.posts', {'platform': platform, 'sentiment': sentiment, 'page': page, 'page_size': page_size})
    return serialize({'items': rows, 'total': await db().posts.count_documents(query), 'page': page, 'page_size': page_size})


class ClassificationCorrection(BaseModel):
    label: Label
    severity: Literal['low', 'medium', 'high'] | None = None
    relevance: Literal['relevant', 'noise']
    reason: str = Field(default='', max_length=300)


@app.put('/api/posts/{post_id}/classification')
async def correct_classification(post_id: str, value: ClassificationCorrection, user=Depends(admin)):
    if not ObjectId.is_valid(post_id):
        raise HTTPException(422, 'Invalid post id')
    database = db()
    query = {'_id': ObjectId(post_id), **POST_SCOPE, 'demo': config().seed_mock_data}
    post = await database.posts.find_one(query)
    if not post:
        raise HTTPException(404, 'Post not found')
    old = post.get('sentiment') or {}
    previous_feedback = post.get('classification_feedback')
    feedback = {
        **value.model_dump(),
        'reason': value.reason.strip(),
        'original_label': previous_feedback.get('original_label') if previous_feedback else old.get('label'),
        'text_key': correction_text_key(_text_for_classification(post)),
        'corrected_at': now(),
    }
    query['classification_feedback'] = previous_feedback
    query['sentiment'] = post.get('sentiment')
    update = {'$set': {
        'sentiment': {**old, 'label': value.label, 'confidence': 1, 'reason': feedback['reason'] or 'Human-reviewed sentiment.',
                      'model_used': 'human-review', 'review_required': False, 'classified_at': now()},
        'classification_feedback': feedback, 'classification_status': 'classified',
        'sentiment_schema_version': 10,
    }, '$unset': {'classification_error': '', 'hf_candidate': ''}}
    if (value.label != 'negative' or value.relevance == 'noise') and (
        (post.get('telegram_notification') or {}).get('status') == 'pending'
    ):
        query['telegram_notification.status'] = 'pending'
        update['$unset']['telegram_notification'] = ''
    if not (await database.posts.update_one(query, update)).matched_count:
        raise HTTPException(409, 'The post changed. Reopen it and retry.')
    await audit(database, user, 'posts.correct_classification', {
        'post_id': post_id, 'previous_label': old.get('label'), **value.model_dump(),
    })
    await rollup(database)
    return {'label': value.label}


@app.post('/api/posts/{post_id}/replies')
async def post_replies(post_id: str, user=Depends(current_user)):
    try:
        oid = ObjectId(post_id)
    except Exception:
        raise HTTPException(422, 'Invalid post id') from None
    row = await db().posts.find_one({'_id': oid, **POST_SCOPE}, {'content': 1, 'platform': 1})
    if not row:
        raise HTTPException(404, 'Post not found')
    try:
        replies = await content_ai().replies(row)
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from None
    await audit(db(), user, 'posts.generate_replies', {'post_id': post_id})
    return {'replies': replies, 'model': config().gemini_content_model}


@app.get('/api/voices')
async def voices(days: int = Query(7, ge=1, le=30), user=Depends(current_user)):
    end_day = date.fromisoformat(today())
    start_day = (end_day - timedelta(days=days - 1)).isoformat()
    handles = [value.casefold() for value in DEFAULT_X_USERNAMES]
    stats = {
        handle: {
            'username': original, 'author': original, 'avatar_url': '',
            'post_count': 0, 'reach': 0, 'engagement': 0,
            'positive_count': 0, 'negative_count': 0,
            'neutral_count': 0, 'mixed_count': 0,
        }
        for original, handle in zip(DEFAULT_X_USERNAMES, handles)
    }
    query = {
        **POST_SCOPE, 'platform': 'x', 'demo': config().seed_mock_data,
        'published_day': {'$in': reporting_days(start_day, end_day.isoformat())},
        'author_handle': {'$in': handles},
    }
    async for row in db().posts.find(query, {
        'author': 1, 'author_handle': 1, 'author_avatar_url': 1,
        'engagement': 1, 'engagement_score': 1, 'sentiment.label': 1,
    }):
        handle = str(row.get('author_handle') or '').casefold()
        voice = stats.get(handle)
        if not voice:
            continue
        voice['author'] = str(row.get('author') or voice['author'])
        avatar = str(row.get('author_avatar_url') or '')
        if avatar.startswith(('https://', 'http://')):
            voice['avatar_url'] = avatar
        engagement = row.get('engagement') or {}
        voice['post_count'] += 1
        voice['reach'] += int(engagement.get('views') or 0)
        voice['engagement'] += int(row.get('engagement_score') or 0)
        label = (row.get('sentiment') or {}).get('label')
        if label in {'positive', 'negative', 'neutral', 'mixed'}:
            voice[f'{label}_count'] += 1
    ordered = [stats[handle] for handle in handles]
    await audit(db(), user, 'view.voices', {'days': days})
    return serialize({'days': days, 'items': ordered, 'total': len(ordered)})

@app.get('/api/settings')
async def read_settings(user=Depends(current_user)):
    prefs = await settings(db())
    x_usernames = prefs.get('x_usernames', [])
    handles = [str(username).strip().lstrip('@').casefold() for username in x_usernames]
    x_profiles = {}
    if handles:
        async for post_row in db().posts.find({
            'platform': 'x', 'author_handle': {'$in': handles},
        }, {'author_handle': 1, 'author': 1, 'author_avatar_url': 1, 'published_at': 1}).sort('published_at', -1):
            handle = str(post_row.get('author_handle') or '').casefold()
            if handle and handle not in x_profiles:
                x_profiles[handle] = {
                    'author': str(post_row.get('author') or ''),
                    'avatar_url': str(post_row.get('author_avatar_url') or ''),
                }
                if len(x_profiles) == len(set(handles)):
                    break
    return serialize({'keywords': await db().tracked_keywords.find({}, {'_id': 0}).to_list(None),
                      'credentials': await db().platform_credentials.find({'platform': {'$in': PLATFORMS}}, {'encrypted_api_key': 0}).to_list(None),
                      'sources': await statuses(db()), 'model': config().hf_model, 'classifier': classifier_status(),
                      'automation_start_hour': prefs.get('automation_start_hour', DEFAULT_AUTOMATION_START_HOUR),
                      'automation_end_hour': prefs.get('automation_end_hour', DEFAULT_AUTOMATION_END_HOUR),
                      'automation_start_minute': prefs.get('automation_start_minute', DEFAULT_AUTOMATION_START_MINUTE),
                      'automation_end_minute': prefs.get('automation_end_minute', DEFAULT_AUTOMATION_END_MINUTE),
                      'x_usernames': x_usernames,
                      'x_accounts': [{
                          'username': username,
                          **x_profiles.get(str(username).strip().lstrip('@').casefold(), {}),
                      } for username in x_usernames],
                      'active_project': prefs.get('active_project', DEFAULT_MONITORING_PROJECT),
                      'monitoring_projects': [
                          {'id': project_id, 'label': project['label'], 'keywords': project['keywords']}
                          for project_id, project in MONITORING_PROJECTS.items()
                      ],
                      'timezone': config().reporting_timezone})

class Preferences(BaseModel):
    keywords: list[str] = Field(min_length=1, max_length=500)
    x_usernames: list[str] = Field(default_factory=list, max_length=50)
    active_project: str = DEFAULT_MONITORING_PROJECT
    automation_start_hour: int = Field(ge=0, le=22)
    automation_end_hour: int = Field(ge=1, le=23)
    automation_start_minute: int = Field(default=0, ge=0, le=59)
    automation_end_minute: int = Field(default=0, ge=0, le=59)


class ProjectSelection(BaseModel):
    active_project: str


@app.put('/api/project')
async def select_project(value: ProjectSelection, user=Depends(admin)):
    if value.active_project not in MONITORING_PROJECTS:
        raise HTTPException(422, 'Unknown monitoring project')
    await db().settings.update_one({'_id': 'main'}, {
        '$set': {'active_project': value.active_project},
    }, upsert=True)
    await audit(db(), user, 'project.select', {'active_project': value.active_project})
    return {'saved': True, 'active_project': value.active_project}


@app.put('/api/settings')
async def update_settings(value: Preferences, user=Depends(admin)):
    if any(not k.strip() or len(k) > 100 for k in value.keywords):
        raise HTTPException(422, 'Keywords must contain 1-100 characters')
    terms = list(dict.fromkeys(k.strip() for k in value.keywords))
    x_usernames = list(dict.fromkeys(
        username.strip().lstrip('@') for username in value.x_usernames if username.strip()
    ))
    if any(not re.fullmatch(r'[A-Za-z0-9_]{1,30}', username) for username in x_usernames):
        raise HTTPException(422, 'X usernames may contain only letters, numbers and underscores')
    if value.active_project not in MONITORING_PROJECTS:
        raise HTTPException(422, 'Unknown monitoring project')
    start_total = value.automation_start_hour * 60 + value.automation_start_minute
    end_total = value.automation_end_hour * 60 + value.automation_end_minute
    if start_total >= end_total:
        raise HTTPException(422, 'Automation end time must be after start time')
    for term in terms:
        await db().tracked_keywords.update_one({'keyword': term}, {'$set': {'is_active': True}}, upsert=True)
    await db().tracked_keywords.update_many({'keyword': {'$nin': terms}}, {'$set': {'is_active': False}})
    await db().settings.update_one({'_id': 'main'}, {'$set': {
        'automation_start_hour': value.automation_start_hour,
        'automation_end_hour': value.automation_end_hour,
        'automation_start_minute': value.automation_start_minute,
        'automation_end_minute': value.automation_end_minute,
        'x_usernames': x_usernames,
        'active_project': value.active_project,
    }}, upsert=True)
    if config().scheduler_enabled:
        configure_automation_jobs(
            app.state.scheduler, db(), app.state.http,
            value.automation_start_hour, value.automation_end_hour,
            value.automation_start_minute, value.automation_end_minute,
        )
    await audit(db(), user, 'settings.update', {
        'automation_start_hour': value.automation_start_hour,
        'automation_end_hour': value.automation_end_hour,
        'automation_start_minute': value.automation_start_minute,
        'automation_end_minute': value.automation_end_minute,
        'x_username_count': len(x_usernames),
        'active_project': value.active_project,
    })
    return {'saved': True, 'automation_start_hour': value.automation_start_hour,
            'automation_end_hour': value.automation_end_hour,
            'automation_start_minute': value.automation_start_minute,
            'automation_end_minute': value.automation_end_minute}


class CredentialInput(BaseModel):
    platform: Literal['facebook', 'instagram', 'x', 'youtube']
    mode: Literal['official', 'apify'] = 'official'
    api_key: str = Field(min_length=10, max_length=10000)

@app.put('/api/credentials')
async def credentials(value: CredentialInput, user=Depends(admin)):
    if config().seed_mock_data:
        raise HTTPException(409, 'Turn off demo mode before storing real credentials')
    if value.platform == 'youtube' and value.mode != 'official':
        raise HTTPException(422, 'YouTube uses the official Data API')
    if value.platform != 'youtube' and value.mode != 'apify':
        raise HTTPException(422, 'Facebook, Instagram and X use Apify')
    secret = {'api_key': value.api_key}
    await db().platform_credentials.update_one({'platform': value.platform}, {'$set': dict(platform=value.platform, mode=value.mode,
        encrypted_api_key=encrypt(secret), status='pending', error=None)}, upsert=True)
    await audit(db(), user, 'credentials.rotate', {'platform': value.platform})
    return {'saved': True}

@app.post('/api/sync', status_code=202)
async def run_sync(user=Depends(admin)):
    await audit(db(), user, 'ingestion.request')
    task = getattr(app.state, 'manual_sync_task', None)
    if sync_running() or (task and not task.done()):
        return {'accepted': True, 'running': True, 'started': False}
    app.state.manual_sync_task = asyncio.create_task(
        background_manual_sync(db(), app.state.http), name='manual-sync')
    return {'accepted': True, 'running': True, 'started': True}

@app.post('/api/alerts/{day}/resolve')
async def resolve(day: date, user=Depends(admin)):
    result = await db().alerts.update_one({'date': day.isoformat()}, {'$set': {'resolved': True}})
    if not result.matched_count:
        raise HTTPException(404, 'Alert not found')
    await audit(db(), user, 'alert.resolve', {'date': day.isoformat()})
    return {'resolved': True}


@app.get('/api/profile')
async def read_profile(user=Depends(current_user)):
    return {'name': user.get('name') or 'Administrator', 'email': user['email'], 'role': user['role']}


class ProfileInput(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    email: str = Field(min_length=3, max_length=254)
    current_password: str = Field(min_length=1, max_length=72)
    new_password: str = Field(default='', max_length=14)


@app.put('/api/profile')
async def update_profile(value: ProfileInput, user=Depends(current_user)):
    name = ' '.join(value.name.split())
    email = value.email.strip().lower()
    if len(name) < 2 or '@' not in email or '\n' in email or '\r' in email:
        raise HTTPException(422, 'Valid name and email are required')
    if len(value.current_password.encode()) > 72 or not await asyncio.to_thread(
            bcrypt.checkpw, value.current_password.encode(), user['hashed_password'].encode()):
        raise HTTPException(401, 'Current password is incorrect')
    changes = {'name': name, 'email': email}
    if value.new_password:
        if len(value.new_password) < 8 or len(value.new_password) > 14:
            raise HTTPException(422, 'New password must contain 8-14 characters')
        changes['hashed_password'] = (await asyncio.to_thread(
            bcrypt.hashpw, value.new_password.encode(), bcrypt.gensalt())).decode()
    try:
        await db().users.update_one({'_id': user['_id']}, {'$set': changes})
    except DuplicateKeyError:
        raise HTTPException(409, 'Email address is already in use')
    await audit(db(), user, 'profile.update', {'email': email, 'password_changed': bool(value.new_password)})
    return {'saved': True, 'name': name, 'email': email, 'role': user['role']}

class NewUser(BaseModel):
    name: str = Field(max_length=80, pattern=r'\S')
    mobile: str = Field(max_length=30, pattern=r'^\+?[0-9][0-9 ()-]{5,28}[0-9]$')
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=14, max_length=72)
    role: Literal['admin', 'member', 'viewer']


@app.get('/api/team')
async def team(user=Depends(current_user)):
    fields = {'name': 1, 'email': 1, 'role': 1, 'mobile': 1, 'created_at': 1}
    rows = await db().users.find({}, fields).sort('name', 1).to_list(None)
    counts = await db().tickets.aggregate([
        {'$match': {'status': {'$ne': 'resolved'}, 'assignee_id': {'$ne': None}}},
        {'$group': {'_id': '$assignee_id', 'count': {'$sum': 1}}},
    ]).to_list(None)
    totals = {row['_id']: row['count'] for row in counts}
    return serialize([{
        'id': str(row['_id']), 'name': row.get('name') or row['email'].split('@')[0],
        'role': row['role'], 'open_tickets': totals.get(str(row['_id']), 0),
        **({'email': row['email'], 'mobile': row.get('mobile'), 'created_at': row.get('created_at')}
           if user['role'] == 'admin' else {}),
    } for row in rows])


class TicketInput(BaseModel):
    title: str = Field(max_length=150, pattern=r'\S')
    assignee_id: str | None = None
    priority: Literal['low', 'medium', 'high', 'urgent'] = 'medium'
    due: date | None = None
    comment: str = Field(default='', max_length=2000)


@app.get('/api/tickets')
async def list_tickets(user=Depends(current_user)):
    return serialize(await db().tickets.find({}, {'_id': 0, 'comments': 0}).sort('created_at', -1).to_list(None))


def ticket_filter(post_id):
    if not ObjectId.is_valid(post_id):
        raise HTTPException(422, 'Invalid ticket reference')
    return {'_id': ObjectId(post_id)}


@app.get('/api/tickets/{post_id}')
async def ticket_details(post_id: str, user=Depends(current_user)):
    query = ticket_filter(post_id)
    ticket = await db().tickets.find_one(query, {'_id': 0})
    if not ticket:
        raise HTTPException(404, 'Ticket not found')
    source = await db().posts.find_one({**query, **POST_SCOPE}, {'_id': 0, 'author': 1, 'content': 1, 'url': 1})
    return serialize({**ticket, 'source': source})


@app.delete('/api/tickets/{post_id}', status_code=204)
async def delete_ticket(post_id: str, user=Depends(admin)):
    if not (await db().tickets.delete_one(ticket_filter(post_id))).deleted_count:
        raise HTTPException(404, 'Ticket not found')
    await audit(db(), user, 'ticket.delete', {'post_id': post_id})
    return Response(status_code=204)


class TicketUpdate(BaseModel):
    status: Literal['open', 'in_progress', 'resolved']
    priority: Literal['low', 'medium', 'high', 'urgent']
    assignee_id: str | None = None
    due: date | None = None
    comment: str = Field(default='', max_length=2000)


async def ticket_assignee(database, assignee_id):
    if not assignee_id:
        return None
    if not ObjectId.is_valid(assignee_id):
        raise HTTPException(422, 'Invalid assignee')
    person = await database.users.find_one({'_id': ObjectId(assignee_id), 'role': {'$in': ['admin', 'member']}})
    if not person:
        raise HTTPException(422, 'Choose an active team member')
    return person.get('name') or person['email'].split('@')[0]


@app.put('/api/tickets/{post_id}')
async def update_ticket(post_id: str, value: TicketUpdate, user=Depends(current_user)):
    if user['role'] not in ('admin', 'member'):
        raise HTTPException(403, 'Only admins and members can update tickets')
    query = ticket_filter(post_id)
    changes = value.model_dump(mode='json', exclude={'comment'})
    changes.update(assignee=await ticket_assignee(db(), value.assignee_id), updated_at=now())
    update = {'$set': changes}
    if value.comment.strip():
        update['$push'] = {'comments': {'text': value.comment.strip(), 'at': changes['updated_at'],
                                        'author': user.get('name') or user.get('email', '').split('@')[0]}}
    if not (await db().tickets.update_one(query, update)).matched_count:
        raise HTTPException(404, 'Ticket not found')
    await audit(db(), user, 'ticket.update', {'post_id': post_id, 'status': value.status})
    return await ticket_details(post_id, user)


@app.post('/api/posts/{post_id}/tickets', status_code=201)
async def raise_ticket(post_id: str, value: TicketInput, user=Depends(current_user)):
    if user['role'] not in ('admin', 'member'):
        raise HTTPException(403, 'Only admins and members can raise tickets')
    if not ObjectId.is_valid(post_id):
        raise HTTPException(422, 'Invalid post id')
    database = db()
    post = await database.posts.find_one({'_id': ObjectId(post_id), **POST_SCOPE, 'demo': config().seed_mock_data})
    if not post:
        raise HTTPException(404, 'Post not found')
    assignee = await ticket_assignee(database, value.assignee_id)
    ticket = {
        **value.model_dump(mode='json'), 'title': value.title.strip(), 'comment': value.comment.strip(),
        'id': f"GD-{post['platform'].upper()}-{post_id[-8:]}", 'post_id': post_id,
        'platform': post['platform'], 'assignee': assignee, 'status': 'open',
        'raised_by': user.get('name') or user.get('email', '').split('@')[0],
        'created_at': now(), 'updated_at': now(),
    }
    try:
        await database.tickets.insert_one({'_id': post['_id'], **ticket})
    except DuplicateKeyError:
        raise HTTPException(409, 'A ticket already exists for this post') from None
    await audit(database, user, 'ticket.create', {'post_id': post_id, 'ticket_id': ticket['id']})
    return serialize(ticket)

@app.post('/api/users', status_code=201)
async def add_user(value: NewUser, user=Depends(admin)):
    if '@' not in value.email or len(value.password.encode()) > 72:
        raise HTTPException(422, 'Valid email and password at most 72 bytes required')
    hashed = await asyncio.to_thread(bcrypt.hashpw, value.password.encode(), bcrypt.gensalt())
    try:
        await db().users.insert_one(dict(name=value.name.strip(), mobile=value.mobile.strip(), created_at=now(),
                                         email=value.email.strip().lower(), hashed_password=hashed.decode(), role=value.role))
    except DuplicateKeyError:
        raise HTTPException(409, 'User already exists')
    await audit(db(), user, 'user.create', {'email': value.email, 'role': value.role})
    return {'created': True}

@app.get('/api/explore')
async def explore(q: str = Query('', max_length=200), author: str = Query('', max_length=100),
                  platform: Platform | None = None, sentiment: Label | None = None,
                  hours: Literal['24', '168', '720', 'all'] = '168',
                  project: str | None = None, minimum: int = Query(0, ge=0),
                  metric: Literal['likes', 'engagement'] = 'likes',
                  sort: Literal['latest', 'likes', 'engagement'] = 'latest',
                  noise: Literal['exclude', 'include', 'only'] = 'include',
                  page: int = Query(1, ge=1, le=10000), user=Depends(current_user)):
    query = {**POST_SCOPE, 'demo': config().seed_mock_data,
             'platform': platform if platform else {'$in': analytics_platforms()}}
    if hours != 'all':
        query['published_at'] = {'$gte': now() - timedelta(hours=int(hours))}
    if q.strip():
        query['content'] = {'$regex': re.escape(q.strip()), '$options': 'i'}
    if sentiment:
        query['sentiment.label'] = sentiment
    if minimum:
        query['engagement.likes' if metric == 'likes' else 'engagement_score'] = {'$gte': minimum}
    if noise != 'include':
        query['classification_feedback.relevance'] = 'noise' if noise == 'only' else {'$ne': 'noise'}
    if project is None:
        project = (await settings(db())).get('active_project', DEFAULT_MONITORING_PROJECT)
    if project != 'all' and project not in MONITORING_PROJECTS:
        raise HTTPException(422, 'Unknown project')
    clauses = [query]
    if project_clause := project_content_clause(project):
        clauses.append(project_clause)
    if author.strip().lstrip('@'):
        match = {'$regex': re.escape(author.strip().lstrip('@')), '$options': 'i'}
        clauses.append({'$or': [{'author': match}, {'author_handle': match}]})
    query = {'$and': clauses}
    sort_field = {'latest': 'published_at', 'likes': 'engagement.likes', 'engagement': 'engagement_score'}[sort]
    cursor = db().posts.find(query, {'ai_summary': 0}).sort([(sort_field, -1), ('_id', -1)])
    return serialize({'items': await cursor.skip((page - 1) * 20).limit(20).to_list(20),
                      'total': await db().posts.count_documents(query)})


@app.get('/api/activity')
async def workspace_activity(user=Depends(admin)):
    rows = await db().audit_logs.find({'action': {'$in': [
        'posts.correct_classification', 'ticket.create', 'ticket.update', 'ticket.delete',
        'export.csv', 'export.pdf', 'knowledge.add',
    ]}}).sort('timestamp', -1).limit(100).to_list(100)
    ids = [ObjectId(row['user_id']) for row in rows if ObjectId.is_valid(row.get('user_id', ''))]
    users = await db().users.find({'_id': {'$in': ids}}, {'name': 1, 'email': 1}).to_list(None)
    names = {str(person['_id']): person.get('name') or person.get('email', '').split('@')[0] for person in users}
    post_ids = [ObjectId(row['meta']['post_id']) for row in rows
                if ObjectId.is_valid((row.get('meta') or {}).get('post_id', ''))]
    posts = await db().posts.find({'_id': {'$in': post_ids}}, {'platform': 1, 'content': 1, 'url': 1}).to_list(None)
    sources = {str(post['_id']): {'platform': post.get('platform'), 'text': (post.get('content') or '')[:160],
                                 'url': post.get('url')} for post in posts}
    return serialize([{
        '_id': row['_id'], 'timestamp': row['timestamp'], 'action': row['action'], 'meta': row.get('meta') or {},
        'actor': row.get('actor') or names.get(row.get('user_id')),
        'source': sources.get((row.get('meta') or {}).get('post_id')),
    } for row in rows])


@app.get('/api/knowledge')
async def knowledge_list(q: str = Query('', max_length=150), user=Depends(current_user)):
    query = {}
    if q.strip():
        match = {'$regex': re.escape(q.strip()), '$options': 'i'}
        query['$or'] = [{'title': match}, {'text': match}]
    return serialize(await db().knowledge.find(query).sort('created_at', -1).limit(50).to_list(50))


@app.post('/api/knowledge', status_code=201)
async def knowledge_add(title: str = Form(max_length=150), kind: Literal['text', 'link', 'pdf'] = Form(),
                        text: str = Form('', max_length=30000), file: UploadFile | None = File(None),
                        user=Depends(admin)):
    title, text = title.strip(), text.strip()
    if not title:
        raise HTTPException(422, 'A title is required')
    if kind == 'pdf':
        if not file:
            raise HTTPException(422, 'Choose a PDF')
        raw = await file.read(2_000_001)
        if len(raw) > 2_000_000 or not raw.startswith(b'%PDF-'):
            raise HTTPException(422, 'Choose a PDF up to 2 MB')
        def extract():
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(raw))
            return '\n'.join((page.extract_text() or '')[:3000] for page in reader.pages[:10])[:30000].strip()
        try:
            text = await asyncio.to_thread(extract)
        except Exception:
            raise HTTPException(422, 'Could not read this PDF') from None
    if not text or (kind == 'link' and not re.fullmatch(r'https?://[^\s]+', text, re.I)):
        raise HTTPException(422, 'Add text, a valid HTTP(S) link, or a PDF with selectable text')
    await db().knowledge.insert_one({'title': title, 'kind': kind, 'text': text, 'created_at': now()})
    await audit(db(), user, 'knowledge.add', {'title': title, 'kind': kind})
    return {'saved': True}


@app.get('/api/reports')
async def report_history(user=Depends(current_user)):
    return serialize(await db().reports.find({}, {'content': 0}).sort('created_at', -1).limit(30).to_list(30))


@app.get('/api/reports/{report_id}')
async def saved_report(report_id: str, user=Depends(current_user)):
    if not ObjectId.is_valid(report_id):
        raise HTTPException(404, 'Report not found')
    report = await db().reports.find_one({'_id': ObjectId(report_id)})
    if not report:
        raise HTTPException(404, 'Report not found')
    return Response(report['content'], media_type=report['mime'],
                    headers={'Content-Disposition': f'attachment; filename="{report["filename"]}"'})


@app.post('/api/reports')
@app.get('/api/export')
async def export(period: Literal['daily', 'weekly', 'monthly'] = 'daily', format: Literal['csv', 'pdf'] = 'csv',
                 sentiment: Literal['all', 'positive', 'negative', 'neutral', 'mixed'] = 'all',
                 request: Request = None, user=Depends(current_user)):
    count = {'daily': 1, 'weekly': 7, 'monthly': 30}[period]
    end_day = today()
    start = (date.fromisoformat(end_day) - timedelta(days=count - 1)).isoformat()
    source_rows = await statuses(db())
    included = analytics_platforms()
    rows = await db().daily_aggregates.find({'content_scope': YOUTUBE_CONTENT_SCOPE, 'date': {'$gte': start, '$lte': today()}, 'platform': {'$in': included}}, {'_id': 0}).sort([('date', 1), ('platform', 1)]).to_list(None)
    fields = ['date', 'platform', 'positive_count', 'negative_count', 'neutral_count', 'mixed_count', 'total_count', 'negativity_index']
    source_status = '; '.join(f'{s["platform"]}: {s["source"]}/{s["status"]}' for s in source_rows)
    if format == 'csv':
        selected_field = f'{sentiment}_count' if sentiment != 'all' else None
        csv_fields = fields + ['sentiment_filter', 'selected_count', 'mode', 'source_status']
        stream = io.StringIO(); writer = csv.DictWriter(stream, fieldnames=csv_fields, extrasaction='ignore'); writer.writeheader()
        writer.writerows([{
            **r,
            'sentiment_filter': sentiment,
            'selected_count': r.get(selected_field, 0) if selected_field else r.get('total_count', 0),
            'mode': 'DEMO' if config().seed_mock_data else 'LIVE',
            'source_status': source_status,
        } for r in rows])
        content = stream.getvalue().encode('utf-8-sig'); mime = 'text/csv'
    else:
        sentiment_match = ({'$in': ['positive', 'negative', 'neutral', 'mixed']}
                           if sentiment == 'all' else sentiment)
        sentiment_posts = await db().posts.find({
            **POST_SCOPE,
            'published_day': {'$in': reporting_days(start, end_day)},
            'platform': {'$in': included},
            'sentiment.label': sentiment_match,
            'demo': config().seed_mock_data,
        }, {
            '_id': 0, 'platform': 1, 'author': 1, 'content': 1, 'url': 1,
            'published_at': 1, 'engagement': 1, 'engagement_score': 1,
            'sentiment.label': 1, 'sentiment.confidence': 1,
        }).sort([('platform', 1), ('published_at', -1)]).to_list(None)
        stream = io.BytesIO()
        build_sentiment_pdf(
            stream,
            start=start,
            end=end_day,
            period=period,
            timezone_name=config().reporting_timezone,
            rows=rows,
            sentiment_posts=sentiment_posts,
            sentiment_filter=sentiment,
            demo=config().seed_mock_data,
        )
        content = stream.getvalue(); mime = 'application/pdf'
    await audit(db(), user, 'export.' + format, {'period': period, 'sentiment': sentiment})
    filename = f'garudadrishti-{period}-{sentiment}-{end_day}.{format}'
    if request is not None and request.method == 'POST':
        if len(content) > 12_000_000:
            raise HTTPException(413, 'Choose a shorter period to save this report')
        totals = {label: sum(row.get(f'{label}_count', 0) for row in rows if row['platform'] == 'overall')
                  for label in ('positive', 'negative', 'neutral', 'mixed')}
        await db().reports.insert_one({'period': period, 'format': format, 'sentiment': sentiment,
                                      'created_at': now(), 'filename': filename, 'mime': mime,
                                      'totals': totals, 'content': content})
    return Response(content, media_type=mime, headers={'Content-Disposition': f'attachment; filename="{filename}"'})
