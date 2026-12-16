import calendar
import os
import json
import random
from datetime import datetime, date, timedelta
from flask import Flask, request, redirect, url_for, session, flash, render_template, jsonify, send_from_directory
from flask_apscheduler import APScheduler
from flask_sqlalchemy import SQLAlchemy
from werkzeug.utils import secure_filename
from uuid import uuid4
import re
from PIL import Image
from sqlalchemy import or_
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
from pywebpush import webpush, WebPushException
import requests
from urllib.parse import urlparse

load_dotenv()

# ==========================================
# 1. APP CONFIGURATION
# ==========================================
# template_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), 'templates'))

# 1. Grab the absolute path of the directory this file is in
app = Flask(__name__)
basedir = os.path.abspath(os.path.dirname(__file__))
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///' + os.path.join(basedir, 'app.db')
app.config['SECRET_KEY'] = 'a-new-super-secret-key-that-is-different'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['UPLOAD_FOLDER'] = os.path.join(basedir, 'static', 'uploads') # Must be absolute so it matches Flask's static_folder regardless of process cwd (e.g. PythonAnywhere WSGI)
app.config['BACKUP_FOLDER'] = os.path.join(os.path.dirname(__file__), 'backups')
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024 # 16MB max upload size
app.config['VAPID_PUBLIC_KEY'] = os.environ.get('VAPID_PUBLIC_KEY')
app.config['VAPID_PRIVATE_KEY'] = os.environ.get('VAPID_PRIVATE_KEY')
app.config['VAPID_CLAIM_EMAIL'] = os.environ.get('VAPID_CLAIM_EMAIL', 'mailto:admin@example.com')

db = SQLAlchemy(app)
scheduler = APScheduler()

def archive_done_tasks_job():
    """Find tasks in 'done' status and move them to 'archived'."""
    with app.app_context():
        print("Running daily archive job...")
        tasks_to_archive = ActionItem.query.filter_by(status='done').all()
        if tasks_to_archive:
            for task in tasks_to_archive:
                task.status = 'archived'
            db.session.commit()
            print(f"Archived {len(tasks_to_archive)} tasks.")
        else:
            print("No tasks to archive.")

def daily_backup_job():
    """Creates a daily backup if changes have been made since the last one."""
    with app.app_context():
        backup_dir = app.config['BACKUP_FOLDER']
        os.makedirs(backup_dir, exist_ok=True)

        last_activity = ActivityLog.query.order_by(ActivityLog.timestamp.desc()).first()
        if not last_activity:
            print("Backup job: No activity found, skipping backup.")
            return

        backup_files = sorted([f for f in os.listdir(backup_dir) if f.endswith('.json')], reverse=True)

        if backup_files:
            latest_backup_file = backup_files[0]
            latest_backup_path = os.path.join(backup_dir, latest_backup_file)
            last_backup_time = datetime.fromtimestamp(os.path.getmtime(latest_backup_path))

            # Compare naive datetimes
            if last_activity.timestamp.replace(tzinfo=None) <= last_backup_time:
                print(f"Backup job: No new activity since last backup at {last_backup_time.strftime('%Y-%m-%d %H:%M:%S')}. Skipping.")
                return

        # If we're here, we need to create a backup
        backup_filename = f"gtd_backup_{get_local_now().strftime('%Y%m%d_%H%M%S')}.json"
        filepath = os.path.join(backup_dir, backup_filename)
        
        try:
            with open(filepath, 'w') as f:
                json.dump(get_export_data(), f, indent=2)
            print(f"Successfully created data backup: {backup_filename}")
            log_activity(session.get('user_id'), 'system_backup', f"Created data backup: {backup_filename}")
        except Exception as e:
            print(f"Error creating backup file: {e}")

def send_push_to_user(user_id, title, body, url='/'):
    """Sends a web push notification to every device the given user has subscribed on."""
    if not app.config.get('VAPID_PRIVATE_KEY'):
        print("Push not sent: VAPID keys are not configured.")
        return
    subscriptions = PushSubscription.query.filter_by(user_id=user_id).all()
    payload = json.dumps({'title': title, 'body': body, 'url': url})
    for sub in subscriptions:
        try:
            webpush(
                subscription_info={
                    'endpoint': sub.endpoint,
                    'keys': {'p256dh': sub.p256dh, 'auth': sub.auth}
                },
                data=payload,
                vapid_private_key=app.config['VAPID_PRIVATE_KEY'],
                vapid_claims={'sub': app.config['VAPID_CLAIM_EMAIL']}
            )
        except WebPushException as ex:
            status_code = ex.response.status_code if ex.response is not None else None
            if status_code in (404, 410):
                # Subscription is gone (unsubscribed/expired) — remove it.
                db.session.delete(sub)
                db.session.commit()
            else:
                print(f"Push failed for user {user_id}: {ex}")

PUSH_REMINDER_DEFAULTS = {
    'push_reminder_enabled': 'true',
    'push_reminder_time': '07:00',
    'push_reminder_title': 'Tasks Today',
    'push_reminder_body': 'You have {count} task(s) scheduled for today.'
}

INSPIRATIONAL_QUOTE_DEFAULTS = {
    'inspirational_quotes_enabled': 'false',
    'inspirational_quotes_interval': '30',
    'inspirational_quotes_mode': 'random',
}

def get_inspirational_quote_settings():
    result = {}
    for key, default in INSPIRATIONAL_QUOTE_DEFAULTS.items():
        setting = db.session.get(Setting, key)
        result[key] = setting.value if setting and setting.value else default
    result['inspirational_quotes_enabled'] = result['inspirational_quotes_enabled'] == 'true'
    try:
        result['inspirational_quotes_interval'] = max(5, min(3600, int(result['inspirational_quotes_interval'])))
    except (TypeError, ValueError):
        result['inspirational_quotes_interval'] = 30
    if result['inspirational_quotes_mode'] not in ('random', 'next'):
        result['inspirational_quotes_mode'] = 'random'
    return result

def select_inspirational_quote(household_id):
    quotes = InspirationalQuote.query.filter_by(household_id=household_id).order_by(
        InspirationalQuote.sort_order.asc(),
        InspirationalQuote.id.asc()
    ).all()
    if not quotes:
        return None

    settings = get_inspirational_quote_settings()
    if settings['inspirational_quotes_mode'] == 'next':
        last_setting = db.session.get(Setting, 'inspirational_quotes_last_id')
        try:
            last_id = int(last_setting.value) if last_setting else None
        except (TypeError, ValueError):
            last_id = None

        quote = next((item for item in quotes if item.id > (last_id or 0)), quotes[0])
        last_setting = last_setting or Setting(key='inspirational_quotes_last_id')
        last_setting.value = str(quote.id)
        db.session.add(last_setting)
        db.session.commit()
        return quote

    history_setting = db.session.get(Setting, 'inspirational_quotes_random_history')
    try:
        history = json.loads(history_setting.value) if history_setting and history_setting.value else []
    except (TypeError, ValueError, json.JSONDecodeError):
        history = []
    history = [quote_id for quote_id in history if isinstance(quote_id, int)]

    available = [quote for quote in quotes if quote.id not in history]
    if not available:
        history = []
        available = quotes

    quote = random.choice(available)
    history.append(quote.id)
    history_setting = history_setting or Setting(key='inspirational_quotes_random_history')
    history_setting.value = json.dumps(history)
    db.session.add(history_setting)
    db.session.commit()
    return quote

def get_push_reminder_settings():
    """Reads the configurable daily task-reminder push settings, falling back to defaults."""
    result = {}
    for key, default in PUSH_REMINDER_DEFAULTS.items():
        setting = db.session.get(Setting, key)
        result[key] = setting.value if setting and setting.value else default
    result['push_reminder_enabled'] = result['push_reminder_enabled'] == 'true'
    return result

def push_due_reminders_job():
    """Sends each user with tasks due today a push notification, once per day at the configured time."""
    with app.app_context():
        settings = get_push_reminder_settings()
        if not settings['push_reminder_enabled']:
            return

        now = get_local_now()
        try:
            reminder_hour, reminder_minute = (int(part) for part in settings['push_reminder_time'].split(':'))
        except (ValueError, AttributeError):
            reminder_hour, reminder_minute = 7, 0
        if now.hour != reminder_hour or now.minute != reminder_minute:
            return

        today_str = now.date().isoformat()
        last_sent_setting = db.session.get(Setting, 'push_reminder_last_sent_date')
        if last_sent_setting and last_sent_setting.value == today_str:
            return

        today_start = datetime(now.year, now.month, now.day)
        tomorrow_start = today_start + timedelta(days=1)
        due_today_tasks = ActionItem.query.filter(
            ActionItem.status.notin_(['done', 'archived']),
            ActionItem.is_deleted == False,
            ActionItem.due_date >= today_start,
            ActionItem.due_date < tomorrow_start,
            ActionItem.owner_user_id != None
        ).all()

        counts_by_owner = {}
        for task in due_today_tasks:
            counts_by_owner[task.owner_user_id] = counts_by_owner.get(task.owner_user_id, 0) + 1

        for owner_id, count in counts_by_owner.items():
            try:
                body = settings['push_reminder_body'].format(count=count)
            except (KeyError, IndexError):
                body = f"You have {count} task(s) scheduled for today."
            send_push_to_user(owner_id, settings['push_reminder_title'], body, url='/kanban')

        last_sent_setting = last_sent_setting or Setting(key='push_reminder_last_sent_date')
        last_sent_setting.value = today_str
        db.session.add(last_sent_setting)
        db.session.commit()

PER_PAGE = 10 # Constant for pagination

def get_local_now():
    """Returns current time in Central Time (US/Chicago) as a naive datetime for SQLite."""
    return datetime.now(ZoneInfo("America/Chicago")).replace(tzinfo=None)

BUILD_TIMESTAMP = datetime.fromtimestamp(
    os.path.getmtime(__file__), ZoneInfo("America/Chicago")
).strftime('%Y-%m-%d %H:%M %Z')

def get_task_defaults(household_id):
    household = db.session.get(Household, household_id) if household_id else None
    time_estimate = household.default_task_time_estimate if household and household.default_task_time_estimate is not None else 15
    due_days = household.default_task_due_days if household and household.default_task_due_days is not None else 14
    energy_level = household.default_task_energy_level if household and household.default_task_energy_level else 'Low'
    due_date = (get_local_now() + timedelta(days=due_days)).date()

    return {
        'context': '',
        'time_estimate': time_estimate,
        'due_days': due_days,
        'energy_level': energy_level,
        'due_date': due_date.isoformat()
    }

# ==========================================
# 2. DATABASE MODELS
# ==========================================
class Household(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    created_at = db.Column(db.DateTime, default=get_local_now)
    default_task_context = db.Column(db.String(100), default='')
    default_task_time_estimate = db.Column(db.Integer, default=15)
    default_task_due_days = db.Column(db.Integer, default=14)
    default_task_energy_level = db.Column(db.String(20), default='Low')

class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    household_id = db.Column(db.Integer, db.ForeignKey('household.id'), nullable=False)
    name = db.Column(db.String(50), nullable=False)
    role = db.Column(db.String(20), default='member') # admin, member
    weekday_capacity_points = db.Column(db.Integer, default=20)
    weekend_capacity_points = db.Column(db.Integer, default=30)
    font_preference = db.Column(db.String(20), default='default', nullable=False)

class Project(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    household_id = db.Column(db.Integer, db.ForeignKey('household.id'), nullable=False)
    asset_id = db.Column(db.Integer, db.ForeignKey('asset.id'), nullable=True)
    name = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)
    notes = db.Column(db.Text, nullable=True)
    wiki_enabled = db.Column(db.Boolean, default=False)
    wiki_category = db.Column(db.String(100), nullable=True)
    status = db.Column(db.String(50), default='active') # active, completed
    estimated_cost = db.Column(db.Float, nullable=True)
    due_date = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=get_local_now)
    updated_at = db.Column(db.DateTime, default=get_local_now, onupdate=get_local_now)
    completed_at = db.Column(db.DateTime, nullable=True)
    is_deleted = db.Column(db.Boolean, default=False)
    deleted_at = db.Column(db.DateTime, nullable=True)

    actions = db.relationship('ActionItem', backref='project', lazy=True, order_by="ActionItem.sort_order")
    phases = db.relationship('ProjectPhase', backref='project', lazy=True, order_by='ProjectPhase.sort_order')
    asset = db.relationship('Asset', backref=db.backref('projects', lazy='dynamic'))
    expenses = db.relationship('Expense', backref='project', lazy='dynamic')
    images = db.relationship('ImageAttachment', backref='project', lazy=True)
    supplies = db.relationship('Supply', secondary='project_supply', backref=db.backref('projects', lazy=True))

class ProjectPhase(db.Model):
    __tablename__ = 'project_phase'
    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey('project.id'), nullable=False)
    household_id = db.Column(db.Integer, db.ForeignKey('household.id'), nullable=False)
    name = db.Column(db.String(100), nullable=False)
    sort_order = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, default=get_local_now)
    is_deleted = db.Column(db.Boolean, default=False)
    deleted_at = db.Column(db.DateTime, nullable=True)

    actions = db.relationship('ActionItem', backref='phase', lazy=True)

class InboxItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    household_id = db.Column(db.Integer, db.ForeignKey('household.id'), nullable=False)
    captured_by_user_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    title = db.Column(db.String(200), nullable=False)
    context = db.Column(db.String(100), nullable=True)
    note = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=get_local_now)
    processed_at = db.Column(db.DateTime, nullable=True)
    converted_action_id = db.Column(db.Integer, db.ForeignKey('action_item.id'), nullable=True)

action_asset = db.Table('action_asset',
    db.Column('action_id', db.Integer, db.ForeignKey('action_item.id'), primary_key=True),
    db.Column('asset_id', db.Integer, db.ForeignKey('asset.id'), primary_key=True)
)

action_supply = db.Table('action_supply',
    db.Column('action_id', db.Integer, db.ForeignKey('action_item.id'), primary_key=True),
    db.Column('supply_id', db.Integer, db.ForeignKey('supply.id'), primary_key=True)
)

asset_supply = db.Table('asset_supply',
    db.Column('asset_id', db.Integer, db.ForeignKey('asset.id'), primary_key=True),
    db.Column('supply_id', db.Integer, db.ForeignKey('supply.id'), primary_key=True)
)

project_supply = db.Table('project_supply',
    db.Column('project_id', db.Integer, db.ForeignKey('project.id'), primary_key=True),
    db.Column('supply_id', db.Integer, db.ForeignKey('supply.id'), primary_key=True)
)

action_collaborators = db.Table('action_collaborators',
    db.Column('action_item_id', db.Integer, db.ForeignKey('action_item.id'), primary_key=True),
    db.Column('user_id', db.Integer, db.ForeignKey('user.id'), primary_key=True)
)

class ActionItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    household_id = db.Column(db.Integer, db.ForeignKey('household.id'), nullable=False)
    project_id = db.Column(db.Integer, db.ForeignKey('project.id'), nullable=True)
    phase_id = db.Column(db.Integer, db.ForeignKey('project_phase.id'), nullable=True)
    title = db.Column(db.String(200), nullable=False)
    context = db.Column(db.String(100), nullable=True)
    description = db.Column(db.Text, nullable=True)
    item_type = db.Column(db.String(20), default='task') # task, chore, errand,
    status = db.Column(db.String(20), default='icebox') # icebox, ready, in_progress, blocked, done, waiting, someday, archived
    complexity_fib = db.Column(db.Integer, default=1)
    base_points = db.Column(db.Integer, default=10)
    time_estimate = db.Column(db.Integer, nullable=True) # In minutes
    energy_level = db.Column(db.String(20), nullable=True) # e.g., Low, Medium, High
    blocked_reason = db.Column(db.Text, nullable=True)
    blocked_by_task_id = db.Column(db.Integer, db.ForeignKey('action_item.id'), nullable=True)
    owner_user_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    created_at = db.Column(db.DateTime, default=get_local_now)
    status_changed_at = db.Column(db.DateTime, default=get_local_now)
    completed_at = db.Column(db.DateTime, nullable=True)
    due_date = db.Column(db.DateTime, nullable=True)
    sort_order = db.Column(db.Integer, default=0)

    is_recurring = db.Column(db.Boolean, default=False)
    recur_interval = db.Column(db.Integer, default=1)
    recur_unit = db.Column(db.String(20)) # days, weeks, months
    is_deleted = db.Column(db.Boolean, default=False)
    deleted_at = db.Column(db.DateTime, nullable=True)

    lat = db.Column(db.Float, nullable=True)
    lng = db.Column(db.Float, nullable=True)

    url = db.Column(db.String(2048), nullable=True)
    url_title = db.Column(db.String(500), nullable=True)

    owner = db.relationship('User', foreign_keys=[owner_user_id], backref='owned_actions')
    blocked_by_task = db.relationship('ActionItem', remote_side=[id], foreign_keys=[blocked_by_task_id])
    assets = db.relationship('Asset', secondary=action_asset, backref=db.backref('actions', lazy=True))
    supplies = db.relationship('Supply', secondary=action_supply, backref=db.backref('actions', lazy=True))
    collaborators = db.relationship('User', secondary=action_collaborators, lazy='subquery', backref=db.backref('collaborations', lazy=True))
    images = db.relationship('ImageAttachment', backref='action_item', lazy=True)

    @property
    def ready_days(self):
        if self.status != 'ready':
            return 0.0
        ref_time = self.status_changed_at or self.created_at
        if not ref_time:
            return 0.0
        now = get_local_now()
        delta = (now - ref_time).total_seconds()
        return max(0.0, delta / 86400.0)

class ActivityLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    action_type = db.Column(db.String(50))
    description = db.Column(db.String(255))
    timestamp = db.Column(db.DateTime, default=get_local_now)

class Asset(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    household_id = db.Column(db.Integer, db.ForeignKey('household.id'), nullable=False)
    name = db.Column(db.String(100), nullable=False)
    category = db.Column(db.String(50))
    context = db.Column(db.String(100))
    status = db.Column(db.String(50), default='available')
    notes = db.Column(db.Text)
    checked_out_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    checked_out_at = db.Column(db.DateTime, nullable=True)
    qr_code_ref = db.Column(db.String(100), unique=True, nullable=True)
    purchase_url = db.Column(db.String(500))
    brand = db.Column(db.String(100), nullable=True)
    estimated_value = db.Column(db.Float, nullable=True)
    condition = db.Column(db.String(50), nullable=True) # e.g., New, Used, For Parts
    manual_url = db.Column(db.String(500), nullable=True)
    image_filename = db.Column(db.String(255), nullable=True)
    offer_price = db.Column(db.Float, nullable=True)
    is_for_sale = db.Column(db.Boolean, default=False)
    is_deleted = db.Column(db.Boolean, default=False)
    deleted_at = db.Column(db.DateTime, nullable=True)

    power_source = db.Column(db.String(50))
    battery_type = db.Column(db.String(50))
    battery_lifespan_days = db.Column(db.Integer, nullable=True)

    maintenance_schedules = db.relationship('MaintenanceSchedule', backref='asset', lazy=True)
    expenses = db.relationship('Expense', backref='asset_rel', lazy=True)
    supplies = db.relationship('Supply', secondary=asset_supply, backref=db.backref('assets', lazy=True))

class MaintenanceSchedule(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    asset_id = db.Column(db.Integer, db.ForeignKey('asset.id'), nullable=False)
    name = db.Column(db.String(100), nullable=False)
    frequency_days = db.Column(db.Integer, nullable=False)
    last_completed = db.Column(db.DateTime, nullable=True)
    next_due = db.Column(db.DateTime, nullable=True)

class Expense(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    asset_id = db.Column(db.Integer, db.ForeignKey('asset.id'), nullable=True)
    project_id = db.Column(db.Integer, db.ForeignKey('project.id'), nullable=True)
    amount = db.Column(db.Float, nullable=False)
    description = db.Column(db.String(200))
    notes = db.Column(db.Text, nullable=True)
    date = db.Column(db.DateTime, default=get_local_now)
    source = db.Column(db.String(100), nullable=True) # e.g., Home Depot, Amazon
    url = db.Column(db.String(500), nullable=True) # Optional product/receipt URL

    is_maintenance = db.Column(db.Boolean, default=False)
    maintenance_schedule_id = db.Column(db.Integer, db.ForeignKey('maintenance_schedule.id'), nullable=True)
    is_deleted = db.Column(db.Boolean, default=False)
    deleted_at = db.Column(db.DateTime, nullable=True)

class Supply(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    household_id = db.Column(db.Integer, db.ForeignKey('household.id'), nullable=False)
    name = db.Column(db.String(100), nullable=False)
    quantity = db.Column(db.Integer, default=1)
    reorder_threshold = db.Column(db.Integer, default=0)
    auto_add_to_shopping = db.Column(db.Boolean, default=True)
    context = db.Column(db.String(100))
    purchase_url = db.Column(db.String(500))
    store_name = db.Column(db.String(100))
    image_filename = db.Column(db.String(255), nullable=True)
    is_deleted = db.Column(db.Boolean, default=False)
    deleted_at = db.Column(db.DateTime, nullable=True)

class ImageAttachment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    household_id = db.Column(db.Integer, db.ForeignKey('household.id'), nullable=False)
    filename = db.Column(db.String(255), nullable=False)
    project_id = db.Column(db.Integer, db.ForeignKey('project.id'), nullable=True)
    action_item_id = db.Column(db.Integer, db.ForeignKey('action_item.id'), nullable=True)
    caption = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=get_local_now)


class WikiPage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    household_id = db.Column(db.Integer, db.ForeignKey('household.id'), nullable=False)
    title = db.Column(db.String(200), nullable=False)
    category = db.Column(db.String(100), nullable=True)
    content = db.Column(db.Text, nullable=True)
    is_deleted = db.Column(db.Boolean, default=False)
    deleted_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=get_local_now)
    updated_at = db.Column(db.DateTime, default=get_local_now, onupdate=get_local_now)

    images = db.relationship('WikiPageImage', backref='wiki_page', lazy=True, cascade='all, delete-orphan')


class WikiPageImage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    household_id = db.Column(db.Integer, db.ForeignKey('household.id'), nullable=False)
    wiki_page_id = db.Column(db.Integer, db.ForeignKey('wiki_page.id'), nullable=False)
    filename = db.Column(db.String(255), nullable=False)
    caption = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=get_local_now)


class Routine(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    household_id = db.Column(db.Integer, db.ForeignKey('household.id'), nullable=False)
    owner_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    name = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)
    schedule_type = db.Column(db.String(20), default='morning')  # morning, evening, custom
    reset_time = db.Column(db.String(5), nullable=True)
    is_deleted = db.Column(db.Boolean, default=False)
    deleted_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=get_local_now)
    updated_at = db.Column(db.DateTime, default=get_local_now, onupdate=get_local_now)

    steps = db.relationship('RoutineStep', backref='routine', lazy=True, cascade='all, delete-orphan',
                            order_by='RoutineStep.sort_order')
    owner = db.relationship('User', backref='routines_owned', lazy=True)


class RoutineStep(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    household_id = db.Column(db.Integer, db.ForeignKey('household.id'), nullable=False)
    routine_id = db.Column(db.Integer, db.ForeignKey('routine.id'), nullable=False)
    title = db.Column(db.String(255), nullable=False)
    notes = db.Column(db.Text, nullable=True)
    sort_order = db.Column(db.Integer, default=0)
    is_deleted = db.Column(db.Boolean, default=False)
    deleted_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=get_local_now)

    images = db.relationship('RoutineStepImage', backref='step', lazy=True, cascade='all, delete-orphan',
                             order_by='RoutineStepImage.created_at')


class RoutineStepImage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    household_id = db.Column(db.Integer, db.ForeignKey('household.id'), nullable=False)
    routine_step_id = db.Column(db.Integer, db.ForeignKey('routine_step.id'), nullable=False)
    filename = db.Column(db.String(255), nullable=False)
    caption = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=get_local_now)


class RoutineCompletion(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    household_id = db.Column(db.Integer, db.ForeignKey('household.id'), nullable=False)
    routine_id = db.Column(db.Integer, db.ForeignKey('routine.id'), nullable=False)
    routine_step_id = db.Column(db.Integer, db.ForeignKey('routine_step.id'), nullable=False)
    completion_date = db.Column(db.Date, nullable=False)
    completed_at = db.Column(db.DateTime, default=get_local_now)


class HouseholdList(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    household_id = db.Column(db.Integer, db.ForeignKey('household.id'), nullable=False)
    owner_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    name = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)
    tags = db.Column(db.String(200), nullable=True)
    location_context = db.Column(db.String(100), nullable=True)
    is_deleted = db.Column(db.Boolean, default=False)
    deleted_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=get_local_now)

    items = db.relationship('ListItem', backref='list', lazy=True, cascade="all, delete-orphan", order_by="ListItem.sort_order")
    owner = db.relationship('User', backref='lists_owned', lazy=True)

class ListItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    household_id = db.Column(db.Integer, db.ForeignKey('household.id'), nullable=False)
    list_id = db.Column(db.Integer, db.ForeignKey('household_list.id'), nullable=True)
    content = db.Column(db.String(255), nullable=False)
    is_checked = db.Column(db.Boolean, default=False)
    sort_order = db.Column(db.Integer, default=0)
    is_deleted = db.Column(db.Boolean, default=False)
    deleted_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=get_local_now)

class PushSubscription(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    endpoint = db.Column(db.Text, nullable=False, unique=True)
    p256dh = db.Column(db.String(255), nullable=False)
    auth = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, default=get_local_now)

    user = db.relationship('User', backref=db.backref('push_subscriptions', cascade='all, delete-orphan'))

class Setting(db.Model):
    key = db.Column(db.String(50), primary_key=True)
    value = db.Column(db.String(255), nullable=False)

class InspirationalQuote(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    household_id = db.Column(db.Integer, db.ForeignKey('household.id'), nullable=False)
    text = db.Column(db.String(500), nullable=False)
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    created_at = db.Column(db.DateTime, default=get_local_now)

def slugify(text):
    # Simple slugify suitable for filenames
    text = (text or '').lower()
    text = re.sub(r'[^a-z0-9]+', '-', text)
    text = text.strip('-')
    return text or 'unassigned'

def format_context(text, default='general'):
    """Formats a string into a context tag: lowercase, no spaces, starts with @."""
    if not text or not text.strip():
        if default is None:
            return None
        text = default
    # Lowercase, remove spaces, and strip any existing @ symbols
    clean_text = text.lower().replace(' ', '').replace('@', '')
    if not clean_text:
        if default is None:
            return None
        clean_text = default.lower().replace(' ', '').replace('@', '')
    # Prepend the @ symbol
    return '@' + clean_text

def log_activity(user_id, action_type, description):
    if user_id:
        db.session.add(ActivityLog(user_id=user_id, action_type=action_type, description=description))
        db.session.commit()

def fetch_url_metadata(url):
    """
    Fetches page title and meta description from a URL.
    Returns a dict with 'title' and 'description' keys.
    Returns empty dict if beautifulsoup4 is not installed or fetch fails.
    """
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        # BeautifulSoup not installed, return empty metadata
        return {'title': None, 'description': None}
    
    try:
        # Set timeout and user-agent to avoid being blocked
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
        }
        response = requests.get(url, timeout=5, headers=headers)
        response.raise_for_status()
        
        soup = BeautifulSoup(response.content, 'html.parser')
        
        # Get title
        title = None
        if soup.title:
            title = soup.title.string
        elif soup.find('meta', property='og:title'):
            title = soup.find('meta', property='og:title').get('content')
        
        # Get description
        description = None
        meta_desc = soup.find('meta', attrs={'name': 'description'})
        if meta_desc:
            description = meta_desc.get('content')
        elif soup.find('meta', property='og:description'):
            description = soup.find('meta', property='og:description').get('content')
        
        return {
            'title': title.strip() if title else None,
            'description': description.strip() if description else None
        }
    except Exception as e:
        # Return empty dict if fetch fails
        return {'title': None, 'description': None}

def humanize_time(dt, past_tense='{} ago', future_tense='in {}'):
    """
    Returns a human-readable string representing the time difference between now and dt.
    """
    if not dt: return ""

    now = get_local_now()
    if isinstance(dt, date) and not isinstance(dt, datetime):
        dt = datetime.combine(dt, datetime.min.time())

    diff = now - dt
    
    # Determine tense and get total seconds
    seconds = diff.total_seconds()
    if seconds < 0:
        tense = future_tense
        seconds = abs(seconds)
    else:
        tense = past_tense

    if seconds < 60:
        return "just now"

    diff = abs(diff)
    days = diff.days
    
    def plural(n, unit):
        return f"{n} {unit}" if n == 1 else f"{n} {unit}s"

    if days >= 365: return tense.format(plural(days // 365, "year"))
    if days >= 30: return tense.format(plural(days // 30, "month"))
    if days > 0: return tense.format(plural(days, "day"))
    if seconds >= 3600: return tense.format(plural(int(seconds // 3600), "hour"))
    if seconds >= 60: return tense.format(plural(int(seconds // 60), "minute"))
    return "just now"

def relative_due_date(dt):
    """Returns a relative label for a task's calendar due date."""
    if not dt:
        return ""
    due_date = dt.date() if isinstance(dt, datetime) else dt
    days_until_due = (due_date - get_local_now().date()).days
    if days_until_due == 0:
        return "today"
    if days_until_due == 1:
        return "tomorrow"
    if days_until_due == -1:
        return "yesterday"
    if days_until_due > 1:
        return f"in {days_until_due} days"
    return f"{abs(days_until_due)} days ago"

# ==========================================
# 4. UTILS & MIDDLEWARE
# ==========================================
@app.context_processor
def inject_global_data():
    current_user_id = session.get('user_id')
    current_user = db.session.get(User, current_user_id) if current_user_id else None
    all_users = User.query.all()
    font_preference = current_user.font_preference if current_user and current_user.font_preference else 'default'

    # Data for global modals and forms
    hid = session.get('household_id')
    # Get UI settings
    flash_dismiss_time_setting = db.session.get(Setting, 'flash_dismiss_time')
    flash_dismiss_time = int(flash_dismiss_time_setting.value) if flash_dismiss_time_setting else 2000
    feature_descriptions_setting = db.session.get(Setting, 'show_feature_descriptions')
    show_feature_descriptions = feature_descriptions_setting.value == 'true' if feature_descriptions_setting else True
    ready_staleness_enabled_setting = db.session.get(Setting, 'ready_staleness_enabled')
    ready_staleness_enabled = ready_staleness_enabled_setting.value == 'true' if ready_staleness_enabled_setting else True
    ready_staleness_days_setting = db.session.get(Setting, 'ready_staleness_days')
    try:
        ready_staleness_days = int(ready_staleness_days_setting.value) if ready_staleness_days_setting else 2
    except (ValueError, AttributeError):
        ready_staleness_days = 2
    inspirational_quotes = get_inspirational_quote_settings()
    task_defaults = get_task_defaults(hid)

    all_projects = Project.query.filter_by(household_id=hid, status='active', is_deleted=False).order_by(Project.name).all() if hid else []

    # Global unprocessed inbox count
    unproc_inbox = InboxItem.query.filter_by(household_id=hid, processed_at=None).count() if hid else 0

    # Dynamic Page Titles
    endpoints = {
        'dashboard': 'Dashboard',
        'leaderboard': 'Leaderboard',
        'kanban': 'Board',
        'inbox': 'Inbox',
        'today_done_view': 'Today',
        'context_report': 'Context Report',
        'review': 'Review',
        'icebox_view': 'Icebox',
        'manage_projects': 'Projects',
        'wiki_index': 'Wiki',
        'manage_routines': 'Routines',
        'routine_detail': 'Routine',
        'wiki_page_new': 'New Wiki Page',
        'wiki_page_detail': 'Wiki Page',
        'wiki_page_edit': 'Edit Wiki Page',
        'manage_lists': 'Lists',
        'manage_expenses': 'Expenses',
        'someday_view': 'Someday/Maybe',
        'calendar_view': 'Calendar',
        'assets': 'Assets',
        'supplies': 'Supplies',
        'project_detail': 'Project Details',
        'edit_project': 'Edit Project',
        'view_list': 'List Details',
        'asset_detail': 'Asset Details',
        'manage_users': 'Users',
        'search': 'Search',
        'archive_view': 'Archive',
        'run_archive_job': 'Run Archive Job', # For manual trigger
        'settings_view': 'Settings'
    }
    page_title = endpoints.get(request.endpoint, '')
    page_introductions = {
        'dashboard': ('Your Dashboard', 'Use this snapshot to see recent progress and keep your trusted system current.'),
        'kanban': ('Choose the Next Action', 'The board holds work you have decided is actionable. Pull one clear next action at a time and keep the rest visible without holding it in your head.'),
        'inbox': ('Capture First', 'Put every incoming thought here quickly. In GTD, capture comes before deciding what the item means or what to do with it.'),
        'review': ('Reflect and Re-engage', 'Use the review to identify stale, blocked, overdue, and unassigned work so every commitment has a clear next action.'),
        'icebox_view': ('Clarify Before You Commit', 'These items have been considered but are not active yet. Move only the work you are ready to make actionable onto the board.'),
        'someday_view': ('Keep Possibilities Without Pressure', 'Store ideas you may want to pursue later. Review them regularly, but keep them out of your active commitments until the time is right.'),
        'manage_projects': ('Track Desired Outcomes', 'A project is any outcome that needs more than one action. Keep its next physical action on the board so the project keeps moving.'),
        'wiki_index': ('Keep and Find Household Knowledge', 'Turn eligible projects into reusable procedures, guides, and reference notes for everyone in the household.'),
        'manage_routines': ('Build Repeatable Procedures', 'Create ordered daily routines, check off each step, and add photos for procedures that are easier to see than describe.'),
        'manage_lists': ('Organize Reference and Checklists', 'Use lists for reusable information and collections that do not need to compete with your next actions.'),
        'manage_expenses': ('Record Household Spending', 'Capture expenses with their related project so planning reflects the full cost of your commitments.'),
        'assets': ('Maintain What You Own', 'Keep useful details about household assets here, then turn maintenance needs into clear next actions when they arise.'),
        'supplies': ('Keep Supplies Reliable', 'Track consumables and reorder points so routine needs become visible before they turn into interruptions.'),
        'calendar_view': ('Honor the Hard Landscape', 'Use the calendar for date-specific commitments. Keep flexible work on the board, where you can choose it in context.'),
        'context_report': ('Work by Context', 'GTD contexts group actions by where, when, or how you can do them, making it easier to choose useful work in the moment.'),
        'expense_report': ('Review Spending Patterns', 'Regular review turns captured expense data into better household decisions.'),
        'today_done_view': ('Notice Completed Work', 'Review completed work across any day or time span to build trust in your system and recognize progress.'),
        'leaderboard': ('Celebrate Meaningful Progress', 'Use the leaderboard to notice completed commitments and recognize consistent follow-through across the household.'),
        'search': ('Find Work Quickly', 'Search tasks and projects across your household, including completed and archived records.'),
        'archive_view': ('Keep a Record', 'Completed work is archived so your active lists stay focused while past outcomes remain available for reference.'),
        'settings_view': ('Tune Your Trusted System', 'Set defaults and display preferences that make capturing and clarifying new tasks fast and consistent.'),
        'manage_users': ('Share Commitments Clearly', 'Keep household members visible so ownership and capacity are clear when you organize next actions.'),
        'help_view': ('Learn the Workflow', 'Use these guides to build the capture, clarify, organize, reflect, and engage habits at the heart of GTD.')
    }
    page_intro = page_introductions.get(request.endpoint)

    nav_links = {
        'Core': {
            'kanban': 'Board',
            'search': 'Search',
            'inbox': 'My Tasks',
            'review': 'Review',
            'icebox_view': 'Icebox',
            'help_view': 'Help',
        },
        'Reports': {
            'today_done_view': 'Today',
            'leaderboard': 'Leaderboard',
            'context_report': 'Context Report',
            'expense_report': 'Expense Report',
            'calendar_view': 'Calendar',
        },
        'Management': {
            'manage_projects': 'Projects',
            'wiki_index': 'Wiki',
            'manage_routines': 'Routines',
            'manage_lists': 'Lists',
            'manage_expenses': 'Expenses',
            'assets': 'Assets',
            'supplies': 'Supplies',
            'archive_view': 'Archive',
        },
        'Admin': {
            'settings_view': 'Settings',
        }
    }

    return dict(
        current_user=current_user,
        all_users=all_users,
        font_preference=font_preference,
        all_projects=all_projects,
        all_assets=Asset.query.filter_by(household_id=hid).order_by(Asset.name).all() if hid else [],
        today=get_local_now().date(),
        unproc_inbox=unproc_inbox,
        page_title=page_title,
        nav_links=nav_links,
        flash_dismiss_time=flash_dismiss_time,
        task_defaults=task_defaults,
        show_feature_descriptions=show_feature_descriptions,
        ready_staleness_enabled=ready_staleness_enabled,
        ready_staleness_days=ready_staleness_days,
        inspirational_quotes=inspirational_quotes,
        page_intro=page_intro,
        build_timestamp=BUILD_TIMESTAMP,
        vapid_public_key=app.config.get('VAPID_PUBLIC_KEY')
    )
first_run = True

def setup_db():
    # Ensure the database tables exist and seed minimal data once per process
    db.create_all()
    run_migrations()
    if not Household.query.first():
        h = Household(name="Local Household")
        db.session.add(h)
        db.session.commit()
        u1 = User(name="Admin", role="admin", household_id=h.id)
        # Create backup folder on first run
        os.makedirs(app.config['BACKUP_FOLDER'], exist_ok=True)
        u2 = User(name="Member", role="member", household_id=h.id)
        db.session.add_all([u1, u2])
        db.session.commit()

        p1 = Project(household_id=h.id, name="Garage Organization", description="Clean out the garage before winter so we can park both cars inside.")
        db.session.add(p1)

        drone = Asset(household_id=h.id, name="Drone Kit", category="electronics", context="Office", power_source="Battery", battery_type="Proprietary Lipo", battery_lifespan_days=365)
        vw = Asset(household_id=h.id, name="VW Wagen", category="vehicle", context="Garage", power_source="Gas")
        cleaner = Supply(household_id=h.id, name="Toilet Cleaner", quantity=1, reorder_threshold=0, context="Kitchen pantry")

        oil = Supply(household_id=h.id, name="Synthetic Oil 5W-30", quantity=2, reorder_threshold=1, context="Garage")
        oil_filter = Supply(household_id=h.id, name="Oil Filter", quantity=1, reorder_threshold=0, context="Garage")

        db.session.add_all([drone, vw, cleaner, oil, oil_filter])
        vw.supplies.extend([oil, oil_filter])
        db.session.commit()

        vw_oil = MaintenanceSchedule(asset_id=vw.id, name="Synthetic Oil Change", frequency_days=180, next_due=get_local_now() + timedelta(days=30))
        drone_bat = MaintenanceSchedule(asset_id=drone.id, name="Replace Battery", frequency_days=365, next_due=get_local_now() - timedelta(days=5))
        db.session.add_all([vw_oil, drone_bat])
        db.session.commit()

    app._setup_done = True


@app.before_request
def ensure_session_user():
    # Keep session population separate from DB setup so requests don't fail if DB was empty
    if 'user_id' not in session and request.endpoint not in ['static', None]:
        first_user = User.query.first()
        if first_user:
            session['user_id'] = first_user.id
            session['household_id'] = first_user.household_id

def calculate_next_due_date(current_date, interval, unit):
    if not current_date:
        current_date = get_local_now()
    if unit == 'days':
        return current_date + timedelta(days=interval)
    elif unit == 'weeks':
        return current_date + timedelta(weeks=interval)
    elif unit == 'months':
        new_month = current_date.month + interval
        year = current_date.year + (new_month - 1) // 12
        month = (new_month - 1) % 12 + 1
        return current_date.replace(year=year, month=month)
    return current_date

@app.route('/logout')
def logout():
    """Logs the current user out by clearing their session."""
    session.clear()
    flash('You have been successfully logged out.', 'info')
    return redirect(url_for('kanban'))

@app.route('/sw.js')
def service_worker():
    """Serves the service worker from the root so its scope covers the whole site."""
    response = send_from_directory(basedir, 'sw.js')
    response.headers['Service-Worker-Allowed'] = '/'
    return response

@app.route('/push/subscribe', methods=['POST'])
def push_subscribe():
    user_id = session.get('user_id')
    if not user_id:
        return jsonify({'error': 'Not logged in'}), 401
    data = request.get_json(silent=True) or {}
    endpoint = data.get('endpoint')
    keys = data.get('keys') or {}
    if not endpoint or not keys.get('p256dh') or not keys.get('auth'):
        return jsonify({'error': 'Invalid subscription payload'}), 400

    sub = PushSubscription.query.filter_by(endpoint=endpoint).first()
    if not sub:
        sub = PushSubscription(endpoint=endpoint)
    sub.user_id = user_id
    sub.p256dh = keys['p256dh']
    sub.auth = keys['auth']
    db.session.add(sub)
    db.session.commit()
    return jsonify({'status': 'subscribed'})

@app.route('/push/unsubscribe', methods=['POST'])
def push_unsubscribe():
    user_id = session.get('user_id')
    if not user_id:
        return jsonify({'error': 'Not logged in'}), 401
    data = request.get_json(silent=True) or {}
    endpoint = data.get('endpoint')
    if endpoint:
        PushSubscription.query.filter_by(endpoint=endpoint, user_id=user_id).delete()
        db.session.commit()
    return jsonify({'status': 'unsubscribed'})

@app.route('/push/test', methods=['POST'])
def push_test():
    user_id = session.get('user_id')
    if not user_id:
        return jsonify({'error': 'Not logged in'}), 401
    send_push_to_user(user_id, 'Test Notification', 'Push notifications are working!', url='/')
    return jsonify({'status': 'sent'})

def run_migrations():
    """One-time or idempotent migrations to run on startup."""
    from sqlalchemy import inspect
    from sqlalchemy.sql import text

    inspector = inspect(db.engine)
    action_item_columns = [c['name'] for c in inspector.get_columns('action_item')]
    household_columns = [c['name'] for c in inspector.get_columns('household')]
    user_columns = [c['name'] for c in inspector.get_columns('user')] if 'user' in inspector.get_table_names() else []
    project_columns = [c['name'] for c in inspector.get_columns('project')]
    expense_columns = [c['name'] for c in inspector.get_columns('expense')]
    asset_columns = [c['name'] for c in inspector.get_columns('asset')]
    supply_columns = [c['name'] for c in inspector.get_columns('supply')]
    project_phase_columns = [c['name'] for c in inspector.get_columns('project_phase')] if 'project_phase' in inspector.get_table_names() else []

    all_tables = inspector.get_table_names()

    db.session.rollback()
    with db.session.begin():
        if 'routine' not in all_tables:
            print("Creating Routine tables...")
            Routine.__table__.create(db.engine)
            RoutineStep.__table__.create(db.engine)
            RoutineStepImage.__table__.create(db.engine)
            RoutineCompletion.__table__.create(db.engine)

        if 'wiki_page' not in all_tables:
            print("Creating Wiki tables...")
            WikiPage.__table__.create(db.engine)
            WikiPageImage.__table__.create(db.engine)

        if 'default_task_context' not in household_columns:
            db.session.execute(text("ALTER TABLE household ADD COLUMN default_task_context VARCHAR(100) DEFAULT 'General'"))
        if 'default_task_time_estimate' not in household_columns:
            db.session.execute(text('ALTER TABLE household ADD COLUMN default_task_time_estimate INTEGER DEFAULT 15'))
        if 'default_task_due_days' not in household_columns:
            db.session.execute(text('ALTER TABLE household ADD COLUMN default_task_due_days INTEGER DEFAULT 14'))
        if 'default_task_energy_level' not in household_columns:
            db.session.execute(text("ALTER TABLE household ADD COLUMN default_task_energy_level VARCHAR(20) DEFAULT 'Low'"))
        if 'font_preference' not in user_columns:
            db.session.execute(text("ALTER TABLE user ADD COLUMN font_preference VARCHAR(20) NOT NULL DEFAULT 'default'"))

        db.session.execute(text("UPDATE household SET default_task_context = 'General' WHERE default_task_context IS NULL"))
        db.session.execute(text('UPDATE household SET default_task_time_estimate = 15 WHERE default_task_time_estimate IS NULL'))
        db.session.execute(text('UPDATE household SET default_task_due_days = 14 WHERE default_task_due_days IS NULL'))
        db.session.execute(text("UPDATE household SET default_task_energy_level = 'Low' WHERE default_task_energy_level IS NULL"))

        if 'project_phase' not in all_tables:
            print("Creating 'project_phase' table...")
            ProjectPhase.__table__.create(db.engine)

        if 'phase_id' not in action_item_columns:
            print("Adding 'phase_id' column to 'action_item' table...")
            db.session.execute(text('ALTER TABLE action_item ADD COLUMN phase_id INTEGER REFERENCES project_phase(id)'))
            print("'phase_id' column added.")

        if 'household_id' not in project_phase_columns:
            print("Adding 'household_id' column to 'project_phase' table...")
            db.session.execute(text('ALTER TABLE project_phase ADD COLUMN household_id INTEGER REFERENCES household(id)'))
            print("'household_id' column added.")

        if 'is_deleted' not in project_phase_columns:
            db.session.execute(text('ALTER TABLE project_phase ADD COLUMN is_deleted BOOLEAN DEFAULT 0'))

        if 'created_at' not in project_phase_columns:
            db.session.execute(text('ALTER TABLE project_phase ADD COLUMN created_at DATETIME'))

        if 'sort_order' not in project_phase_columns:
            db.session.execute(text('ALTER TABLE project_phase ADD COLUMN sort_order INTEGER DEFAULT 0'))

        if 'deleted_at' not in project_phase_columns:
            db.session.execute(text('ALTER TABLE project_phase ADD COLUMN deleted_at DATETIME'))

        if 'blocked_reason' not in action_item_columns:
            print("Adding blocked-task fields to 'action_item' table...")
            db.session.execute(text('ALTER TABLE action_item ADD COLUMN blocked_reason TEXT'))
            db.session.execute(text('ALTER TABLE action_item ADD COLUMN blocked_by_task_id INTEGER REFERENCES action_item(id)'))

        if 'status_changed_at' not in action_item_columns:
            print("Adding 'status_changed_at' column to 'action_item' table...")
            db.session.execute(text('ALTER TABLE action_item ADD COLUMN status_changed_at DATETIME'))
            db.session.execute(text('UPDATE action_item SET status_changed_at = created_at WHERE status_changed_at IS NULL'))

        if 'notes' not in project_columns:
            print("Adding 'notes' column to 'project' table...")
            db.session.execute(text('ALTER TABLE project ADD COLUMN notes TEXT'))

        if 'updated_at' not in project_columns:
            print("Adding 'updated_at' column to 'project' table...")
            db.session.execute(text('ALTER TABLE project ADD COLUMN updated_at DATETIME'))
            db.session.execute(text('UPDATE project SET updated_at = created_at WHERE updated_at IS NULL'))

        if 'wiki_enabled' not in project_columns:
            print("Adding Wiki fields to 'project' table...")
            db.session.execute(text('ALTER TABLE project ADD COLUMN wiki_enabled BOOLEAN DEFAULT 0'))
            db.session.execute(text('ALTER TABLE project ADD COLUMN wiki_category VARCHAR(100)'))

        for project in Project.query.all():
            if not ProjectPhase.query.filter_by(project_id=project.id, is_deleted=False).first():
                db.session.add(ProjectPhase(project_id=project.id, household_id=project.household_id, name='General', sort_order=0))

        for task in ActionItem.query.filter_by(project_id=None).all():
            task.phase_id = None

        for task in ActionItem.query.filter(ActionItem.project_id.isnot(None)).all():
            if task.phase_id is None:
                default_phase = get_default_project_phase(task.project_id)
                if default_phase:
                    task.phase_id = default_phase.id

        if 'is_deleted' not in action_item_columns:
            db.session.execute(text('ALTER TABLE action_item ADD COLUMN is_deleted BOOLEAN DEFAULT 0'))
            db.session.execute(text('ALTER TABLE action_item ADD COLUMN deleted_at DATETIME'))

        if 'sort_order' not in action_item_columns:
            print("Adding 'sort_order' column to 'action_item' table...")
            db.session.execute(text('ALTER TABLE action_item ADD COLUMN sort_order INTEGER DEFAULT 0'))
            print("'sort_order' column added.")

        # Migration 2: Add asset_id column to project if it doesn't exist
        if 'asset_id' not in project_columns:
            print("Adding 'asset_id' column to 'project' table...")
            db.session.execute(text('ALTER TABLE project ADD COLUMN asset_id INTEGER REFERENCES asset(id)'))
            print("'asset_id' column added.")
        
        if 'is_deleted' not in project_columns:
            db.session.execute(text('ALTER TABLE project ADD COLUMN is_deleted BOOLEAN DEFAULT 0'))
            db.session.execute(text('ALTER TABLE project ADD COLUMN deleted_at DATETIME'))

        # Migration 3: Add project_id to expense table
        if 'project_id' not in expense_columns:
            print("Adding 'project_id' column to 'expense' table...")
            db.session.execute(text('ALTER TABLE expense ADD COLUMN project_id INTEGER REFERENCES project(id)'))
            print("'project_id' column added.")

        if 'is_deleted' not in expense_columns:
            db.session.execute(text('ALTER TABLE expense ADD COLUMN is_deleted BOOLEAN DEFAULT 0'))
            db.session.execute(text('ALTER TABLE expense ADD COLUMN deleted_at DATETIME'))

        # Migration 4: Add source and url to expense table
        if 'source' not in expense_columns:
            print("Adding 'source' and 'url' columns to 'expense' table...")
            db.session.execute(text('ALTER TABLE expense ADD COLUMN source VARCHAR(100)'))
            db.session.execute(text('ALTER TABLE expense ADD COLUMN url VARCHAR(500)'))

        if 'notes' not in expense_columns:
            print("Adding 'notes' column to 'expense' table...")
            db.session.execute(text('ALTER TABLE expense ADD COLUMN notes TEXT'))
            print("'notes' column added.")

        # Migration 5: Add time_estimate and energy_level to action_item
        if 'time_estimate' not in action_item_columns:
            print("Adding 'time_estimate' and 'energy_level' columns to 'action_item' table...")
            db.session.execute(text('ALTER TABLE action_item ADD COLUMN time_estimate INTEGER'))
            db.session.execute(text('ALTER TABLE action_item ADD COLUMN energy_level VARCHAR(20)'))

        # Migration 6: Add new optional fields to asset
        if 'brand' not in asset_columns:
            print("Adding new optional fields to 'asset' table...")
            db.session.execute(text('ALTER TABLE asset ADD COLUMN brand VARCHAR(100)'))
            db.session.execute(text('ALTER TABLE asset ADD COLUMN estimated_value FLOAT'))
            db.session.execute(text('ALTER TABLE asset ADD COLUMN condition VARCHAR(50)'))
            db.session.execute(text('ALTER TABLE asset ADD COLUMN manual_url VARCHAR(500)'))

        # Migration 7: Add sales and image fields to asset
        if 'image_filename' not in asset_columns:
            print("Adding sales and image fields to 'asset' table...")
            db.session.execute(text('ALTER TABLE asset ADD COLUMN image_filename VARCHAR(255)'))
            db.session.execute(text('ALTER TABLE asset ADD COLUMN offer_price FLOAT'))
            db.session.execute(text('ALTER TABLE asset ADD COLUMN is_for_sale BOOLEAN DEFAULT 0'))

        if 'is_deleted' not in asset_columns:
            db.session.execute(text('ALTER TABLE asset ADD COLUMN is_deleted BOOLEAN DEFAULT 0'))
            db.session.execute(text('ALTER TABLE asset ADD COLUMN deleted_at DATETIME'))

        # Migration 8: Add soft delete to supply
        if 'is_deleted' not in supply_columns:
            print("Adding soft delete fields to 'supply' table...")
            db.session.execute(text('ALTER TABLE supply ADD COLUMN is_deleted BOOLEAN DEFAULT 0'))
            db.session.execute(text('ALTER TABLE supply ADD COLUMN deleted_at DATETIME'))

        if 'image_filename' not in supply_columns:
            db.session.execute(text('ALTER TABLE supply ADD COLUMN image_filename VARCHAR(255)'))

        # Migration 9: Add estimated_cost and due_date to project
        if 'estimated_cost' not in project_columns:
            print("Adding 'estimated_cost' and 'due_date' columns to 'project' table...")
            db.session.execute(text('ALTER TABLE project ADD COLUMN estimated_cost FLOAT'))
            db.session.execute(text('ALTER TABLE project ADD COLUMN due_date DATETIME'))

        # Migration 6: Create the setting table if it doesn't exist
        if 'setting' not in all_tables:
            print("Creating 'setting' table...")
            Setting.__table__.create(db.engine)
            # Seed the default value
            db.session.add(Setting(key='flash_dismiss_time', value='2000'))

        # One-time migration to format existing context fields
        if 'context_format_migration_20260818' not in [s.key for s in Setting.query.all()]:
            print("Running one-time context formatting migration...")
            models_with_context = [ActionItem, InboxItem, Asset, Supply]
            for model in models_with_context:
                for item in model.query.all():
                    if item.context:
                        item.context = format_context(item.context)
            # Handle HouseholdList's 'location_context' field
            for h_list in HouseholdList.query.all():
                if h_list.location_context:
                    h_list.location_context = format_context(h_list.location_context)
            db.session.add(Setting(key='context_format_migration_20260818', value='done'))
            print("Context formatting migration complete.")
# ==========================================
# 5. JINJA FILTERS
# ==========================================
app.jinja_env.filters['humanize'] = humanize_time
app.jinja_env.filters['relative_due_date'] = relative_due_date
# 5. ROUTES
# ==========================================

# ========== Healthcheck helper & endpoint ==========
def get_health_status():
    """Return a simple health payload: DB connection and basic counts."""
    try:
        # quick raw query to ensure DB engine responds
        from sqlalchemy import text
        db.session.execute(text('SELECT 1'))

        users_count = User.query.count()
        actions_count = ActionItem.query.count()
        unproc_inbox = InboxItem.query.filter_by(processed_at=None).count()
        last_activity = ActivityLog.query.order_by(ActivityLog.timestamp.desc()).first()
        last_activity_ts = last_activity.timestamp.isoformat() if last_activity else None

        return {
            'status': 'ok',
            'db_connected': True,
            'counts': {
                'users': users_count,
                'actions': actions_count,
                'unprocessed_inbox': unproc_inbox
            },
            'last_activity': last_activity_ts
        }
    except Exception as e:
        return {
            'status': 'error',
            'db_connected': False,
            'error': str(e)
        }


@app.route('/health')
def health():
    return jsonify(get_health_status())


@app.route('/')
def kanban():
    hid = session.get('household_id')
    items = ActionItem.query.filter(
        ActionItem.household_id==hid,
        ActionItem.status.notin_(['someday', 'archived', 'icebox']),
        ActionItem.is_deleted == False
    ).order_by(ActionItem.created_at.desc()).all()
    return render_template("kanban.html", items=items)

@app.route('/projects')
def manage_projects():
    hid = session.get('household_id')
    sort_by = request.args.get('sort', 'newest')
    if sort_by not in {'az', 'za', 'newest', 'oldest'}:
        sort_by = 'newest'

    projects = Project.query.filter_by(household_id=hid, status='active', is_deleted=False).all()

    projects_data = []
    for proj in projects:
        total_actions = len(proj.actions)
        completed_actions = sum(1 for action in proj.actions if action.status in ['done', 'archived'])
        percentage_completed = (completed_actions / total_actions * 100) if total_actions > 0 else 0

        total_cost = db.session.query(db.func.sum(Expense.amount)).filter_by(project_id=proj.id).scalar() or 0

        activity_dates = [proj.updated_at, proj.created_at]
        activity_dates.extend(action.status_changed_at for action in proj.actions)
        activity_dates.extend(action.completed_at for action in proj.actions)
        activity_dates.extend(action.created_at for action in proj.actions)
        activity_dates.extend(image.created_at for image in proj.images)
        activity_dates.extend(expense.date for expense in proj.expenses.filter_by(is_deleted=False).all())
        activity_dates.extend(phase.created_at for phase in proj.phases)
        last_touched = max((value for value in activity_dates if value), default=proj.created_at)

        latest_image = max(
            (image for image in proj.images),
            key=lambda image: image.created_at or datetime.min,
            default=None
        )

        projects_data.append({
            'project': proj,
            'percentage_completed': round(percentage_completed),
            'total_cost': total_cost,
            'last_touched': last_touched,
            'thumbnail_filename': latest_image.filename if latest_image else None
        })

    if sort_by == 'az':
        projects_data.sort(key=lambda data: data['project'].name.lower())
    elif sort_by == 'za':
        projects_data.sort(key=lambda data: data['project'].name.lower(), reverse=True)
    elif sort_by == 'oldest':
        projects_data.sort(key=lambda data: data['last_touched'] or datetime.min)
    else:
        projects_data.sort(key=lambda data: data['last_touched'] or datetime.min, reverse=True)

    return render_template('projects.html', projects_data=projects_data, current_sort=sort_by)

@app.route('/wiki')
def wiki_index():
    hid = session.get('household_id')
    q = request.args.get('q', '').strip()
    category = request.args.get('category', '').strip()

    projects = Project.query.filter_by(
        household_id=hid,
        wiki_enabled=True,
        is_deleted=False
    )
    if q:
        term = f'%{q}%'
        projects = projects.join(Asset, Project.asset_id == Asset.id, isouter=True).filter(
            or_(
                Project.name.ilike(term),
                Project.description.ilike(term),
                Project.notes.ilike(term),
                Project.wiki_category.ilike(term),
                Asset.name.ilike(term)
            )
        )

    wiki_projects = projects.order_by(Project.updated_at.desc(), Project.name.asc()).all()
    wiki_pages = WikiPage.query.filter_by(household_id=hid, is_deleted=False)
    if q:
        term = f'%{q}%'
        wiki_pages = wiki_pages.filter(
            or_(
                WikiPage.title.ilike(term),
                WikiPage.category.ilike(term),
                WikiPage.content.ilike(term)
            )
        )
    wiki_pages = wiki_pages.order_by(WikiPage.updated_at.desc(), WikiPage.title.asc()).all()

    def project_category(project):
        if project.wiki_category:
            return project.wiki_category
        if project.asset and project.asset.category:
            return project.asset.category
        return 'General'

    categories = {}
    for project in wiki_projects:
        name = project_category(project)
        categories[name] = categories.get(name, 0) + 1
    for page in wiki_pages:
        name = page.category or 'General'
        categories[name] = categories.get(name, 0) + 1

    if category:
        wiki_projects = [project for project in wiki_projects if project_category(project) == category]
        wiki_pages = [page for page in wiki_pages if (page.category or 'General') == category]

    return render_template(
        'wiki.html',
        projects=wiki_projects,
        wiki_pages=wiki_pages,
        categories=sorted(categories.items(), key=lambda item: item[0].lower()),
        selected_category=category,
        q=q
    )

@app.route('/wiki/pages/new', methods=['GET', 'POST'])
def wiki_page_new():
    hid = session.get('household_id')
    if request.method == 'POST':
        title = (request.form.get('title') or '').strip()
        if not title:
            flash("A Wiki page title is required.", "danger")
            return redirect(url_for('wiki_page_new'))

        page = WikiPage(
            household_id=hid,
            title=title,
            category=(request.form.get('category') or '').strip() or None,
            content=request.form.get('content')
        )
        db.session.add(page)
        db.session.flush()

        image_description = (request.form.get('image_description') or '').strip()
        files = request.files.getlist('images')
        if files and any(file.filename for file in files) and not image_description:
            db.session.rollback()
            flash("Add an image description before uploading images.", "danger")
            return redirect(url_for('wiki_page_new'))

        for file in files:
            if not file.filename:
                continue
            ext = secure_filename(file.filename).rsplit('.', 1)[-1].lower() if '.' in secure_filename(file.filename) else ''
            if ext not in {'png', 'jpg', 'jpeg', 'gif', 'webp'}:
                continue
            os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
            unique_name = f"wiki_{page.id}_{uuid4().hex}.{ext}"
            filepath = os.path.join(app.config['UPLOAD_FOLDER'], unique_name)
            file.save(filepath)
            try:
                thumb_dir = os.path.join(app.config['UPLOAD_FOLDER'], 'thumbs')
                os.makedirs(thumb_dir, exist_ok=True)
                with Image.open(filepath) as im:
                    im = im.convert('RGB')
                    im.thumbnail((400, 400))
                    im.save(os.path.join(thumb_dir, unique_name), format='JPEG', quality=85)
            except Exception as error:
                print('Wiki thumbnail generation failed:', error)
            db.session.add(WikiPageImage(
                household_id=hid,
                wiki_page_id=page.id,
                filename=unique_name,
                caption=image_description
            ))

        db.session.commit()
        flash(f"Wiki page '{page.title}' created.", "success")
        return redirect(url_for('wiki_page_detail', id=page.id))

    return render_template('wiki_page_edit.html', page=None)

@app.route('/wiki/pages/<int:id>', methods=['GET'])
def wiki_page_detail(id):
    page = db.session.get(WikiPage, id)
    if not page or page.household_id != session.get('household_id') or page.is_deleted:
        flash("Wiki page not found.", "danger")
        return redirect(url_for('wiki_index'))
    return render_template('wiki_page_detail.html', page=page)

@app.route('/wiki/pages/<int:id>/edit', methods=['GET', 'POST'])
def wiki_page_edit(id):
    page = db.session.get(WikiPage, id)
    if not page or page.household_id != session.get('household_id') or page.is_deleted:
        flash("Wiki page not found.", "danger")
        return redirect(url_for('wiki_index'))

    if request.method == 'POST':
        title = (request.form.get('title') or '').strip()
        if not title:
            flash("A Wiki page title is required.", "danger")
            return redirect(url_for('wiki_page_edit', id=id))

        page.title = title
        page.category = (request.form.get('category') or '').strip() or None
        page.content = request.form.get('content')

        image_description = (request.form.get('image_description') or '').strip()
        files = request.files.getlist('images')
        if files and any(file.filename for file in files) and not image_description:
            db.session.rollback()
            flash("Add an image description before uploading images.", "danger")
            return redirect(url_for('wiki_page_edit', id=id))

        for file in files:
            if not file.filename:
                continue
            ext = secure_filename(file.filename).rsplit('.', 1)[-1].lower() if '.' in secure_filename(file.filename) else ''
            if ext not in {'png', 'jpg', 'jpeg', 'gif', 'webp'}:
                continue
            os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
            unique_name = f"wiki_{page.id}_{uuid4().hex}.{ext}"
            filepath = os.path.join(app.config['UPLOAD_FOLDER'], unique_name)
            file.save(filepath)
            try:
                thumb_dir = os.path.join(app.config['UPLOAD_FOLDER'], 'thumbs')
                os.makedirs(thumb_dir, exist_ok=True)
                with Image.open(filepath) as im:
                    im = im.convert('RGB')
                    im.thumbnail((400, 400))
                    im.save(os.path.join(thumb_dir, unique_name), format='JPEG', quality=85)
            except Exception as error:
                print('Wiki thumbnail generation failed:', error)
            db.session.add(WikiPageImage(
                household_id=session.get('household_id'),
                wiki_page_id=page.id,
                filename=unique_name,
                caption=image_description
            ))

        db.session.commit()
        flash(f"Wiki page '{page.title}' updated.", "success")
        return redirect(url_for('wiki_page_detail', id=page.id))

    return render_template('wiki_page_edit.html', page=page)

@app.route('/wiki/pages/<int:id>/delete', methods=['POST'])
def wiki_page_delete(id):
    page = db.session.get(WikiPage, id)
    if not page or page.household_id != session.get('household_id'):
        flash("Wiki page not found.", "danger")
        return redirect(url_for('wiki_index'))
    page.is_deleted = True
    page.deleted_at = get_local_now()
    db.session.commit()
    flash(f"Wiki page '{page.title}' deleted.", "success")
    return redirect(url_for('wiki_index'))

@app.route('/wiki/pages/<int:page_id>/images/<int:image_id>/delete', methods=['POST'])
def wiki_page_image_delete(page_id, image_id):
    page = db.session.get(WikiPage, page_id)
    image = db.session.get(WikiPageImage, image_id)
    if not page or not image or page.household_id != session.get('household_id') or image.wiki_page_id != page.id:
        flash("Wiki image not found.", "danger")
        return redirect(url_for('wiki_index'))
    for path in (
        os.path.join(app.config['UPLOAD_FOLDER'], image.filename),
        os.path.join(app.config['UPLOAD_FOLDER'], 'thumbs', image.filename)
    ):
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError as error:
            print('Failed to remove Wiki image:', error)
    db.session.delete(image)
    db.session.commit()
    flash("Wiki image deleted.", "success")
    return redirect(url_for('wiki_page_edit', id=page.id))

@app.route('/wiki/<int:id>')
def wiki_detail(id):
    project = db.session.get(Project, id)
    if not project or project.household_id != session.get('household_id') or not project.wiki_enabled or project.is_deleted:
        flash("Wiki page not found.", "danger")
        return redirect(url_for('wiki_index'))

    phases = ProjectPhase.query.filter_by(
        project_id=project.id,
        is_deleted=False
    ).order_by(ProjectPhase.sort_order.asc(), ProjectPhase.created_at.asc()).all()
    phase_groups = []
    for phase in phases:
        tasks = ActionItem.query.filter_by(
            project_id=project.id,
            phase_id=phase.id,
            is_deleted=False
        ).order_by(ActionItem.sort_order.asc()).all()
        if tasks:
            phase_groups.append({
                'phase': phase,
                'tasks': tasks
            })

    unassigned_tasks = ActionItem.query.filter_by(
        project_id=project.id,
        phase_id=None,
        is_deleted=False
    ).order_by(ActionItem.sort_order.asc()).all()
    if unassigned_tasks:
        phase_groups.insert(0, {'phase': None, 'tasks': unassigned_tasks})

    return render_template(
        'wiki_detail.html',
        project=project,
        phase_groups=phase_groups
    )

@app.route('/projects/add', methods=['POST'])
def add_project():
    due_date_str = request.form.get('due_date')
    p = Project(
        household_id=session.get('household_id'),
        name=request.form.get('name'),
        description=request.form.get('description'),
        notes=request.form.get('notes'),
        wiki_enabled='wiki_enabled' in request.form,
        wiki_category=(request.form.get('wiki_category') or '').strip() or None,
        asset_id=int(request.form.get('asset_id')) if request.form.get('asset_id') else None,
        estimated_cost=float(request.form.get('estimated_cost')) if request.form.get('estimated_cost') else None,
        due_date=datetime.strptime(due_date_str, '%Y-%m-%d') if due_date_str else None
    )
    db.session.add(p)
    db.session.commit()
    default_phase = ProjectPhase(project_id=p.id, household_id=p.household_id, name='General', sort_order=0)
    db.session.add(default_phase)
    db.session.commit()
    flash(f"Created Project: {p.name}", "success")
    return redirect(url_for('manage_projects'))

@app.route('/projects/<int:id>')
def project_detail(id):
    project = db.session.get(Project, id)
    project_expenses = []
    project_expense_total = 0.0
    percentage_completed = 0
    phase_groups = []

    if not project:
        flash("Project not found.", "danger")
        return redirect(url_for('manage_projects'))

    if project:
        project_expenses = project.expenses.order_by(Expense.date.desc()).all()
        project_expense_total = sum(expense.amount for expense in project_expenses)
        total_actions = len(project.actions)
        completed_actions = sum(1 for action in project.actions if action.status in ['done', 'archived'])
        percentage_completed = (completed_actions / total_actions * 100) if total_actions > 0 else 0

        phases = ProjectPhase.query.filter_by(project_id=project.id, is_deleted=False).order_by(ProjectPhase.sort_order.asc(), ProjectPhase.created_at.asc()).all()
        if not phases:
            default_phase = ProjectPhase(project_id=project.id, household_id=project.household_id, name='General', sort_order=0)
            db.session.add(default_phase)
            db.session.commit()
            phases = [default_phase]

        for phase in phases:
            active_tasks = ActionItem.query.filter_by(project_id=project.id, phase_id=phase.id, is_deleted=False).order_by(ActionItem.sort_order.asc()).all()
            phase_groups.append({
                'phase': phase,
                'active_tasks': [task for task in active_tasks if task.status not in ['done', 'archived']],
                'completed_tasks': [task for task in active_tasks if task.status in ['done', 'archived']]
            })

        unassigned_tasks = ActionItem.query.filter_by(project_id=project.id, phase_id=None, is_deleted=False).order_by(ActionItem.sort_order.asc()).all()
        if unassigned_tasks:
            phase_groups.insert(0, {
                'phase': None,
                'active_tasks': [task for task in unassigned_tasks if task.status not in ['done', 'archived']],
                'completed_tasks': [task for task in unassigned_tasks if task.status in ['done', 'archived']],
                'name': 'Unassigned'
            })

    hid = session.get('household_id')
    all_projects = Project.query.filter_by(household_id=hid, is_deleted=False).order_by(Project.name).all() if hid else []
    all_actions = ActionItem.query.filter_by(household_id=hid, is_deleted=False).order_by(ActionItem.title).all() if hid else []

    return render_template('project_detail.html',
                           project=project,
                           project_expenses=project_expenses,
                           project_expense_total=project_expense_total,
                           percentage_completed=round(percentage_completed),
                           all_projects=all_projects,
                           all_actions=all_actions,
                           phase_groups=phase_groups)

@app.route('/projects/<int:id>/phases/add', methods=['POST'])
def add_project_phase(id):
    project = db.session.get(Project, id)
    if not project or project.household_id != session.get('household_id'):
        flash('Project not found.', 'danger')
        return redirect(url_for('manage_projects'))

    name = (request.form.get('name') or '').strip()
    if name:
        next_order = ProjectPhase.query.filter_by(project_id=id, is_deleted=False).count()
        phase = ProjectPhase(project_id=id, household_id=project.household_id, name=name, sort_order=next_order)
        db.session.add(phase)
        db.session.commit()
        flash(f"Added phase '{name}'.", "success")
    else:
        flash('Phase name is required.', 'warning')
    return redirect(url_for('project_detail', id=id))

@app.route('/projects/<int:project_id>/phases/<int:phase_id>/edit', methods=['POST'])
def edit_project_phase(project_id, phase_id):
    phase = db.session.get(ProjectPhase, phase_id)
    if not phase or phase.project_id != project_id or phase.household_id != session.get('household_id') or phase.is_deleted:
        flash('Phase not found.', 'danger')
        return redirect(url_for('project_detail', id=project_id))

    name = (request.form.get('name') or '').strip()
    if not name:
        flash('Phase name is required.', 'warning')
        return redirect(url_for('project_detail', id=project_id))

    phase.name = name
    db.session.commit()
    flash('Phase updated.', 'success')
    return redirect(url_for('project_detail', id=project_id))

@app.route('/projects/<int:project_id>/phases/<int:phase_id>/delete', methods=['POST'])
def delete_project_phase(project_id, phase_id):
    phase = db.session.get(ProjectPhase, phase_id)
    if not phase or phase.project_id != project_id or phase.household_id != session.get('household_id') or phase.is_deleted:
        flash('Phase not found.', 'danger')
        return redirect(url_for('project_detail', id=project_id))

    replacement_phase = ProjectPhase.query.filter(
        ProjectPhase.project_id == project_id,
        ProjectPhase.is_deleted == False,
        ProjectPhase.id != phase_id
    ).order_by(ProjectPhase.sort_order.asc(), ProjectPhase.created_at.asc()).first()
    if not replacement_phase:
        flash('Add another phase before deleting the last active phase.', 'warning')
        return redirect(url_for('project_detail', id=project_id))

    ActionItem.query.filter_by(project_id=project_id, phase_id=phase_id).update(
        {'phase_id': replacement_phase.id}, synchronize_session=False
    )
    phase.is_deleted = True
    phase.deleted_at = get_local_now()
    db.session.commit()
    flash(f"Phase deleted. Its tasks moved to '{replacement_phase.name}'.", 'success')
    return redirect(url_for('project_detail', id=project_id))

@app.route('/projects/<int:id>/reorder_tasks', methods=['POST'])
def reorder_project_tasks(id):
    project = db.session.get(Project, id)
    if not project or project.household_id != session.get('household_id'):
        return jsonify(success=False, message="Project not found"), 404

    order_data = request.json.get('order', [])
    phase_id = request.json.get('phase_id')
    for data in order_data:
        query = db.session.query(ActionItem).filter_by(id=int(data['id']), project_id=id)
        if phase_id is not None:
            query = query.filter_by(phase_id=int(phase_id))
        else:
            query = query.filter_by(phase_id=None)
        query.update({'sort_order': int(data['sort_order'])})
    db.session.commit()
    return jsonify(success=True)

@app.route('/projects/<int:id>/edit', methods=['GET', 'POST'])
def edit_project(id):
    project = db.session.get(Project, id)
    if not project:
        flash("Project not found.", "danger")
        return redirect(url_for('manage_projects'))

    if request.method == 'POST':
        file = request.files.get('image')
        image_description = (request.form.get('image_description') or '').strip()
        if file and file.filename and not image_description:
            flash('Add an image description before uploading an image.', 'danger')
            return redirect(url_for('edit_project', id=id))

        project.name = request.form.get('name')
        project.description = request.form.get('description')
        project.notes = request.form.get('notes')
        project.wiki_enabled = 'wiki_enabled' in request.form
        project.wiki_category = (request.form.get('wiki_category') or '').strip() or None
        project.asset_id = int(request.form.get('asset_id')) if request.form.get('asset_id') else None

        project.estimated_cost = float(request.form.get('estimated_cost')) if request.form.get('estimated_cost') else None
        due_date_str = request.form.get('due_date')
        project.due_date = datetime.strptime(due_date_str, '%Y-%m-%d') if due_date_str else None

        supply_ids = request.form.getlist('supplies')
        project.supplies = Supply.query.filter(Supply.id.in_(supply_ids)).all() if supply_ids else []

        # Handle uploaded image (optional). Require description if uploading an image.
        if file and file.filename:
            filename = secure_filename(file.filename)
            ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
            allowed = {'png', 'jpg', 'jpeg', 'gif', 'webp'}
            if ext in allowed:
                os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

                # Build slug-based name using project name or 'unassigned'
                base_slug = slugify(project.name)
                unique_name = f"{base_slug}_{uuid4().hex}.{ext}"
                filepath = os.path.join(app.config['UPLOAD_FOLDER'], unique_name)
                file.save(filepath)

                # Generate thumbnail
                try:
                    thumb_dir = os.path.join(app.config['UPLOAD_FOLDER'], 'thumbs')
                    os.makedirs(thumb_dir, exist_ok=True)
                    thumb_path = os.path.join(thumb_dir, unique_name)
                    with Image.open(filepath) as im:
                        im = im.convert('RGB')
                        im.thumbnail((400, 400))
                        im.save(thumb_path, format='JPEG', quality=85)
                except Exception as e:
                    # Don't fail the whole request on thumbnailing, just log
                    print('Thumbnail generation failed:', e)

                db.session.add(ImageAttachment(household_id=session.get('household_id'), filename=unique_name, project_id=project.id, caption=image_description))

        db.session.commit()
        log_activity(session.get('user_id'), 'edit_project', f"Updated project: {project.name}")
        flash(f"Project '{project.name}' updated successfully.", "success")
        return redirect(url_for('project_detail', id=id))

    hid = session.get('household_id')
    all_assets = Asset.query.filter_by(household_id=hid).order_by(Asset.name).all()
    all_supplies = Supply.query.filter_by(household_id=hid, is_deleted=False).order_by(Supply.name).all()
    return render_template('project_edit.html', project=project, all_assets=all_assets, all_supplies=all_supplies)

@app.route('/projects/<int:id>/delete', methods=['POST'])
def delete_project(id):
    project = db.session.get(Project, id)
    if project and project.household_id == session.get('household_id'):
        project.is_deleted = True
        project.deleted_at = get_local_now()
        db.session.commit()
        flash(f"Project '{project.name}' deleted.", "success")
    return redirect(url_for('manage_projects'))

@app.route('/projects/<int:id>/toggle', methods=['POST'])
def toggle_project_status(id):
    project = db.session.get(Project, id)
    if project.status == 'active':
        project.status = 'completed'
        project.completed_at = get_local_now()
        flash("Project marked as completed!", "success")
    else:
        project.status = 'active'
        flash("Project reopened.", "info")
    db.session.commit()
    return redirect(url_for('project_detail', id=project.id))

@app.route('/someday')
def someday_view():
    hid = session.get('household_id')
    items = ActionItem.query.filter_by(household_id=hid, status='someday', is_deleted=False).order_by(ActionItem.created_at.desc()).all()
    return render_template('someday.html', items=items)

@app.route('/someday/<int:id>/activate', methods=['POST'])
def activate_someday(id):
    item = db.session.get(ActionItem, id)
    item.status = 'icebox'
    item.status_changed_at = get_local_now()
    db.session.commit()
    flash(f"Activated '{item.title}'! It is now on your active Kanban board.", "success")
    return redirect(url_for('someday_view'))

@app.route('/images/<int:id>/delete', methods=['POST'])
def delete_image(id):
    att = db.session.get(ImageAttachment, id)
    if not att:
        flash('Image not found.', 'danger')
        return redirect(request.referrer or url_for('dashboard'))

    # Ensure household ownership
    if att.household_id != session.get('household_id'):
        flash('Not authorized to delete this image.', 'danger')
        return redirect(request.referrer or url_for('dashboard'))

    # Delete files
    fpath = os.path.join(app.config['UPLOAD_FOLDER'], att.filename)
    thumb = os.path.join(app.config['UPLOAD_FOLDER'], 'thumbs', att.filename)
    try:
        if os.path.exists(fpath):
            os.remove(fpath)
        if os.path.exists(thumb):
            os.remove(thumb)
    except Exception as e:
        print('Failed to remove files for image:', e)

    db.session.delete(att)
    db.session.commit()
    flash('Image deleted.', 'success')
    return redirect(request.referrer or url_for('dashboard'))


@app.route('/images/<int:id>/edit', methods=['POST'])
def edit_image(id):
    att = db.session.get(ImageAttachment, id)
    if not att:
        flash('Image not found.', 'danger')
        return redirect(request.referrer or url_for('dashboard'))

    if att.household_id != session.get('household_id'):
        flash('Not authorized to edit this image.', 'danger')
        return redirect(request.referrer or url_for('dashboard'))

    # Get fields
    caption = request.form.get('caption')
    new_project_id = request.form.get('project_id')
    new_action_id = request.form.get('action_id')

    # Normalize
    new_project_id = int(new_project_id) if new_project_id else None
    new_action_id = int(new_action_id) if new_action_id else None

    # Validate project belongs to household
    if new_project_id:
        proj = db.session.get(Project, new_project_id)
        if not proj or proj.household_id != session.get('household_id'):
            flash('Selected project not found or not authorized.', 'danger')
            return redirect(request.referrer or url_for('dashboard'))
    if new_action_id:
        act = db.session.get(ActionItem, new_action_id)
        if not act or act.household_id != session.get('household_id'):
            flash('Selected action not found or not authorized.', 'danger')
            return redirect(request.referrer or url_for('dashboard'))

    # If project changed, attempt to rename files to new slug prefix while preserving uuid
    try:
        old_filename = att.filename
        namepart, ext = (old_filename.rsplit('.', 1) + [''])[:2]
        # extract uuid part if pattern slug_uuid
        if '_' in namepart:
            parts = namepart.rsplit('_', 1)
            uuidpart = parts[1]
        else:
            uuidpart = uuid4().hex
        target_slug = slugify(db.session.get(Project, new_project_id).name) if new_project_id else (slugify(att.project.name) if att.project else 'unassigned')
        new_filename = f"{target_slug}_{uuidpart}.{ext}"
        if new_filename != old_filename:
            old_path = os.path.join(app.config['UPLOAD_FOLDER'], old_filename)
            new_path = os.path.join(app.config['UPLOAD_FOLDER'], new_filename)
            old_thumb = os.path.join(app.config['UPLOAD_FOLDER'], 'thumbs', old_filename)
            new_thumb = os.path.join(app.config['UPLOAD_FOLDER'], 'thumbs', new_filename)
            # move files if exist
            if os.path.exists(old_path):
                os.replace(old_path, new_path)
            if os.path.exists(old_thumb):
                os.replace(old_thumb, new_thumb)
            att.filename = new_filename
    except Exception as e:
        print('Failed renaming file for image edit:', e)

    # Update associations
    att.caption = caption
    att.project_id = new_project_id
    att.action_item_id = new_action_id
    db.session.commit()
    flash('Image updated.', 'success')
    return redirect(request.referrer or url_for('dashboard'))

@app.route('/inbox')
def inbox():
    hid = session.get('household_id')
    user_id = session.get('user_id')
    inbox_items = InboxItem.query.filter_by(household_id=hid, processed_at=None).order_by(InboxItem.created_at.asc()).all()
    assigned_tasks = ActionItem.query.filter(
        ActionItem.household_id == hid,
        ActionItem.is_deleted == False,
        ActionItem.status.notin_(['done', 'archived']),
        db.or_(
            ActionItem.owner_user_id == user_id,
            ActionItem.collaborators.any(User.id == user_id)
        )
    ).order_by(
        db.case((ActionItem.owner_user_id != user_id, 0), else_=1),
        ActionItem.due_date.is_(None),
        ActionItem.due_date.asc(),
        ActionItem.created_at.desc()
    ).all()

    project_tasks = [t for t in assigned_tasks if t.project_id or t.project]
    non_project_tasks = [t for t in assigned_tasks if not t.project_id and not t.project]

    non_project_tasks_by_context = {}
    for task in non_project_tasks:
        ctx = task.context if (task.context and task.context.strip()) else '@general'
        non_project_tasks_by_context.setdefault(ctx, []).append(task)

    sorted_context_groups = sorted(non_project_tasks_by_context.items(), key=lambda x: x[0].lower())

    return render_template('inbox.html',
                           assigned_tasks=assigned_tasks,
                           project_tasks=project_tasks,
                           non_project_context_groups=sorted_context_groups,
                           inbox_items=inbox_items)

@app.route('/inbox/add', methods=['POST'])
def add_inbox():
    db.session.add(InboxItem(household_id=session['household_id'], captured_by_user_id=session['user_id'],
                             title=request.form.get('title'), context=format_context(request.form.get('context')),
                             note=(request.form.get('note') or '').strip() or None))
    db.session.commit()
    flash("Captured!", "success")
    return redirect(url_for('inbox'))

@app.route('/inbox/add_bulk', methods=['POST'])
def add_inbox_bulk():
    bulk_text = request.form.get('bulk_items', '')
    context = request.form.get('context', '')
    formatted_context = format_context(context)
    items = [line.strip() for line in bulk_text.split('\n') if line.strip()]
    for item_title in items:
        db.session.add(InboxItem(
            household_id=session['household_id'],
            captured_by_user_id=session['user_id'],
            title=item_title,
            context=formatted_context
        ))
    db.session.commit()
    flash(f"Captured {len(items)} items to Inbox!", "success")
    return redirect(url_for('inbox'))

@app.route('/inbox/process/<int:item_id>', methods=['POST'])
def process_inbox(item_id):
    inbox_item = db.session.get(InboxItem, item_id)
    if not inbox_item or inbox_item.household_id != session.get('household_id'):
        flash('Inbox item not found.', 'danger')
        return redirect(url_for('inbox'))

    hid = session['household_id']
    disposition = request.form.get('disposition', 'action')
    title = (request.form.get('title') or inbox_item.title).strip()
    description = (request.form.get('description') or inbox_item.note or '').strip() or None

    if disposition == 'trash':
        inbox_item.processed_at = get_local_now()
        db.session.commit()
        flash(f"Trashed '{inbox_item.title}'.", 'success')
    elif disposition == 'reference':
        page = WikiPage(
            household_id=hid,
            title=title,
            category='Reference',
            content=description
        )
        db.session.add(page)
        inbox_item.processed_at = get_local_now()
        db.session.commit()
        flash(f"Saved '{title}' as a reference.", 'success')
    elif disposition == 'someday':
        try:
            complexity = max(1, min(8, int(request.form.get('complexity_fib') or 1)))
        except (TypeError, ValueError):
            complexity = 1
        action = ActionItem(
            household_id=hid,
            title=title,
            description=description,
            context=format_context(request.form.get('context')),
            status='someday',
            owner_user_id=session['user_id'],
            item_type=request.form.get('item_type') or 'task',
            complexity_fib=complexity
        )
        db.session.add(action)
        inbox_item.processed_at = get_local_now()
        db.session.commit()
        flash(f"Moved '{title}' to Someday/Maybe.", 'success')
    else:
        due_date_str = request.form.get('due_date')
        try:
            due_date = datetime.strptime(due_date_str, '%Y-%m-%d') if due_date_str else None
        except (TypeError, ValueError):
            flash('Enter a valid deadline date.', 'danger')
            return redirect(url_for('inbox'))

        project_id = request.form.get('project_id')
        project_id = int(project_id) if project_id else None
        project_type = request.form.get('project_type', 'single')
        if project_type == 'project':
            project_name = (request.form.get('project_name') or '').strip()
            existing_project_id = request.form.get('existing_project_id')
            if existing_project_id:
                project_id = int(existing_project_id)
            elif project_name:
                project = Project(
                    household_id=hid,
                    name=project_name,
                    description=(request.form.get('desired_outcome') or '').strip() or None,
                    status='active'
                )
                db.session.add(project)
                db.session.flush()
                project_id = project.id
            else:
                flash('Choose an existing project or enter a new project name.', 'danger')
                return redirect(url_for('inbox'))

        if project_id:
            project = db.session.get(Project, project_id)
            if not project or project.household_id != hid or project.is_deleted:
                flash('Selected project is not available.', 'danger')
                return redirect(url_for('inbox'))

        phase_id = request.form.get('phase_id')
        phase_id = int(phase_id) if phase_id else None
        status = request.form.get('status', 'icebox')
        if status not in ('icebox', 'ready', 'in_progress', 'blocked', 'waiting'):
            status = 'icebox'

        sort_order = 0
        if project_id:
            base_phase_id = phase_id or (get_default_project_phase(project_id).id if get_default_project_phase(project_id) else None)
            highest = ActionItem.query.filter_by(project_id=project_id, phase_id=base_phase_id).order_by(ActionItem.sort_order.desc()).first() if base_phase_id else ActionItem.query.filter_by(project_id=project_id).order_by(ActionItem.sort_order.desc()).first()
            sort_order = (highest.sort_order + 1) if highest else 0

        try:
            time_estimate = int(request.form.get('time_estimate')) if request.form.get('time_estimate') else None
        except (TypeError, ValueError):
            time_estimate = None

        try:
            complexity = max(1, min(8, int(request.form.get('complexity_fib') or 1)))
        except (TypeError, ValueError):
            complexity = 1

        action = ActionItem(
            household_id=hid,
            title=title,
            description=description,
            sort_order=sort_order,
            item_type=request.form.get('item_type') or 'task',
            time_estimate=time_estimate,
            energy_level=request.form.get('energy_level') or None,
            complexity_fib=complexity,
            context=format_context(request.form.get('context')),
            project_id=project_id,
            phase_id=phase_id or (get_default_project_phase(project_id).id if project_id and get_default_project_phase(project_id) else None),
            status=status,
            owner_user_id=session['user_id'],
            due_date=due_date
        )
        db.session.add(action)
        db.session.flush()
        inbox_item.converted_action_id = action.id
        inbox_item.processed_at = get_local_now()
        db.session.commit()
        flash(f"Processed '{title}'.", 'success')

    submit_action = request.form.get('submit_action')

    if submit_action == 'save_next':
        # Find the next available inbox item to process
        next_item = InboxItem.query.filter(
            InboxItem.household_id == session['household_id'],
            InboxItem.processed_at == None
        ).order_by(InboxItem.created_at.asc()).first()

        if next_item:
            flash(f"Processed '{inbox_item.title}'. Next up: '{next_item.title}'.", "success")
            # Redirect back to the inbox, with a query param to auto-open the next modal
            return redirect(url_for('inbox', next=next_item.id))
        else:
            flash("Processed the last item. Inbox zero!", "success")
            return redirect(url_for('inbox'))
    else:
        flash(f"Processed '{inbox_item.title}'.", "success")
        # Default "Save and Close" behavior
        return redirect(url_for('inbox'))

@app.route('/save-url')
def save_url():
    """
    Landing page for saving URLs from mobile browser share sheet.
    Accepts URL as query parameter and displays form in modal.
    """
    hid = session.get('household_id')
    if not hid:
        return redirect(url_for('login'))
    
    url = request.args.get('url', '').strip()
    
    metadata = {}
    if url:
        # Validate URL
        try:
            parsed = urlparse(url)
            if not parsed.scheme:
                url = 'https://' + url
            metadata = fetch_url_metadata(url)
        except:
            metadata = {'title': None, 'description': None}
    
    # Get projects for the dropdown
    projects = Project.query.filter_by(household_id=hid, is_deleted=False, status='active').order_by(Project.name).all()
    
    return render_template('save_url.html', 
                          url=url,
                          url_title=metadata.get('title'),
                          url_description=metadata.get('description'),
                          projects=projects)

@app.route('/action/add-from-url', methods=['POST'])
def add_action_from_url():
    """
    Creates an action item from a saved URL.
    Returns JSON response for modal feedback.
    """
    hid = session.get('household_id')
    if not hid:
        return jsonify({'success': False, 'message': 'Not authenticated'}), 401
    
    url = request.json.get('url', '').strip()
    if not url:
        return jsonify({'success': False, 'message': 'URL is required'}), 400
    
    # Validate and normalize URL
    try:
        parsed = urlparse(url)
        if not parsed.scheme:
            url = 'https://' + url
        # Simple validation
        if len(url) > 2048:
            return jsonify({'success': False, 'message': 'URL is too long'}), 400
    except:
        return jsonify({'success': False, 'message': 'Invalid URL'}), 400
    
    title = request.json.get('title', '').strip()
    if not title:
        return jsonify({'success': False, 'message': 'Task title is required'}), 400
    
    description = request.json.get('description', '').strip() or None
    project_id = request.json.get('project_id')
    project_id = int(project_id) if project_id else None
    
    # Validate project if provided
    if project_id:
        project = Project.query.get(project_id)
        if not project or project.household_id != hid or project.is_deleted:
            return jsonify({'success': False, 'message': 'Invalid project'}), 400
        phase_id = get_default_project_phase(project_id).id if get_default_project_phase(project_id) else None
        status = 'ready'
    else:
        phase_id = None
        status = 'icebox'
    
    # Determine sort order
    sort_order = 0
    if project_id:
        highest = ActionItem.query.filter_by(project_id=project_id, phase_id=phase_id).order_by(ActionItem.sort_order.desc()).first() if phase_id else ActionItem.query.filter_by(project_id=project_id).order_by(ActionItem.sort_order.desc()).first()
        sort_order = (highest.sort_order + 1) if highest else 0
    
    # Create action item
    action = ActionItem(
        household_id=hid,
        title=title,
        description=description,
        url=url,
        url_title=request.json.get('url_title') or None,
        status=status,
        project_id=project_id,
        phase_id=phase_id,
        owner_user_id=session.get('user_id'),
        item_type='task',
        sort_order=sort_order
    )
    
    db.session.add(action)
    db.session.commit()
    
    # Log activity
    log_activity(session.get('user_id'), 'create_action_from_url', f"Created task from URL: {url}")
    
    # Send push notification to collaborators
    for collaborator in action.collaborators:
        if collaborator.id != session.get('user_id'):
            send_push_to_user(collaborator.id, 'New task assigned', action.title, url=f"/action/{action.id}/edit")
    
    return jsonify({
        'success': True,
        'message': f"Task '{action.title}' created!",
        'action_id': action.id
    }), 201

@app.route('/action/add', methods=['POST'])
def add_action():
    """Adds a new action item directly, bypassing the inbox."""
    hid = session.get('household_id')
    due_date_str = request.form.get('due_date')
    due_date = datetime.strptime(due_date_str, '%Y-%m-%d') if due_date_str else None

    interval = request.form.get('recur_interval')
    is_recurring = bool(interval and int(interval) > 0)

    project_id = request.form.get('project_id')
    project_id = int(project_id) if project_id else None
    phase_id = request.form.get('phase_id')
    phase_id = int(phase_id) if phase_id else None

    sort_order = 0
    if project_id:
        effective_phase = phase_id or (get_default_project_phase(project_id).id if get_default_project_phase(project_id) else None)
        highest = ActionItem.query.filter_by(project_id=project_id, phase_id=effective_phase).order_by(ActionItem.sort_order.desc()).first() if effective_phase else ActionItem.query.filter_by(project_id=project_id).order_by(ActionItem.sort_order.desc()).first()
        sort_order = (highest.sort_order + 1) if highest else 0

    action = ActionItem(
        household_id=hid,
        title=request.form.get('title'),
        description=(request.form.get('description') or '').strip() or None,
        sort_order=sort_order,
        item_type=request.form.get('item_type', 'task'),
        complexity_fib=int(request.form.get('complexity_fib', 1)),
        time_estimate=int(request.form.get('time_estimate')) if request.form.get('time_estimate') else None,
        energy_level=request.form.get('energy_level'),
        context=format_context(request.form.get('context')),
        project_id=project_id,
        phase_id=phase_id or (get_default_project_phase(project_id).id if project_id and get_default_project_phase(project_id) else None),
        status=request.form.get('status', 'icebox'),
        owner_user_id=session.get('user_id'),
        due_date=due_date,
        is_recurring=is_recurring,
        recur_interval=int(interval) if is_recurring else 1,
        recur_unit=request.form.get('recur_unit') if is_recurring else 'days'
    )
    collaborator_ids = request.form.getlist('collaborators')
    action.collaborators = User.query.filter(User.id.in_(collaborator_ids)).all()

    db.session.add(action)
    db.session.commit()

    acting_user_id = session.get('user_id')
    for collaborator in action.collaborators:
        if collaborator.id != acting_user_id:
            send_push_to_user(collaborator.id, 'New task assigned', action.title, url=f"/action/{action.id}/edit")

    flash(f"New task '{action.title}' created!", "success")
    return redirect(request.referrer or url_for('kanban'))

@app.route('/action/add_bulk', methods=['POST'])
def add_action_bulk():
    """Adds multiple action items directly from the bulk form."""
    hid = session.get('household_id')
    bulk_text = request.form.get('bulk_items', '')
    items = [line.strip() for line in bulk_text.split('\n') if line.strip()]

    project_id = request.form.get('project_id')
    project_id = int(project_id) if project_id else None
    phase_id = request.form.get('phase_id')
    phase_id = int(phase_id) if phase_id else None
    status = request.form.get('status', 'icebox')
    context = request.form.get('context')
    formatted_context = format_context(context)
    task_defaults = get_task_defaults(hid)

    for item_title in items:
        sort_order = 0
        if project_id:
            effective_phase = phase_id or (get_default_project_phase(project_id).id if get_default_project_phase(project_id) else None)
            highest = ActionItem.query.filter_by(project_id=project_id, phase_id=effective_phase).order_by(ActionItem.sort_order.desc()).first() if effective_phase else ActionItem.query.filter_by(project_id=project_id).order_by(ActionItem.sort_order.desc()).first()
            sort_order = (highest.sort_order + 1) if highest else 0

        action = ActionItem(
            household_id=hid,
            title=item_title,
            project_id=project_id,
            phase_id=phase_id or (get_default_project_phase(project_id).id if project_id and get_default_project_phase(project_id) else None),
            status=status,
            context=formatted_context,
            time_estimate=task_defaults['time_estimate'],
            energy_level=task_defaults['energy_level'],
            due_date=datetime.strptime(task_defaults['due_date'], '%Y-%m-%d'),
            sort_order=sort_order,
            owner_user_id=session.get('user_id')
        )
        db.session.add(action)

    db.session.commit()
    flash(f"Bulk added {len(items)} new tasks!", "success")
    return redirect(request.referrer or url_for('kanban'))

@app.route('/action/<int:id>/edit', methods=['GET', 'POST'])
def edit_action(id):
    action = db.session.get(ActionItem, id)
    if request.method == 'POST':
        previous_collaborator_ids = {c.id for c in action.collaborators}
        action.title = request.form.get('title')
        action.item_type = request.form.get('item_type')
        action.complexity_fib = int(request.form.get('complexity_fib'))
        action.time_estimate = int(request.form.get('time_estimate')) if request.form.get('time_estimate') else None
        action.context = format_context(request.form.get('context'))
        action.description = (request.form.get('description') or '').strip() or None
        new_status = request.form.get('status')
        if new_status and new_status != action.status:
            action.status = new_status
            action.status_changed_at = get_local_now()
        if action.status == 'blocked':
            action.blocked_reason = (request.form.get('blocked_reason') or '').strip() or None
            blocked_by_task_id = request.form.get('blocked_by_task_id', type=int)
            blocked_by_task = db.session.get(ActionItem, blocked_by_task_id) if blocked_by_task_id else None
            if blocked_by_task and (blocked_by_task.id == action.id or blocked_by_task.household_id != action.household_id or blocked_by_task.is_deleted):
                flash('Select a valid task in this household as the dependency.', 'danger')
                return redirect(url_for('edit_action', id=action.id))
            action.blocked_by_task_id = blocked_by_task.id if blocked_by_task else None
        else:
            action.blocked_reason = None
            action.blocked_by_task_id = None
        if action.status == 'done' and action.completed_at is None:
            action.completed_at = get_local_now()
            action.owner_user_id = session.get('user_id')
            log_activity(session.get('user_id'), 'completed_task', f"Finished: {action.title}")
        project_id = request.form.get('project_id')
        action.project_id = int(project_id) if project_id else None
        if action.project_id and 'project_notes' in request.form:
            action.project.notes = request.form.get('project_notes')
        phase_id = request.form.get('phase_id')
        action.phase_id = int(phase_id) if phase_id else (get_default_project_phase(action.project_id).id if action.project_id and get_default_project_phase(action.project_id) else None)

        # If project is being set or changed, update sort order
        if action.project_id:
            highest = ActionItem.query.filter_by(project_id=action.project_id, phase_id=action.phase_id).order_by(ActionItem.sort_order.desc()).first() if action.phase_id else ActionItem.query.filter_by(project_id=action.project_id).order_by(ActionItem.sort_order.desc()).first()
            action.sort_order = (highest.sort_order + 1) if highest else 0

        action.is_recurring = 'is_recurring' in request.form
        action.recur_interval = int(request.form.get('recur_interval') or 1)
        action.recur_unit = request.form.get('recur_unit')
        due_date_str = request.form.get('due_date')
        action.due_date = datetime.strptime(due_date_str, '%Y-%m-%d') if due_date_str else None
        asset_ids = request.form.getlist('assets')
        action.assets = Asset.query.filter(Asset.id.in_(asset_ids)).all()
        supply_ids = request.form.getlist('supplies')
        action.supplies = Supply.query.filter(Supply.id.in_(supply_ids)).all()

        collaborator_ids = request.form.getlist('collaborators')
        action.collaborators = User.query.filter(User.id.in_(collaborator_ids)).all()

        # Handle uploaded image (optional). Require description when uploading.
        file = request.files.get('image')
        if file and file.filename:
            filename = secure_filename(file.filename)
            ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
            allowed = {'png', 'jpg', 'jpeg', 'gif', 'webp'}
            if ext in allowed:
                os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

                # Use project slug if available
                base_slug = slugify(action.project.name) if action.project else 'unassigned'
                unique_name = f"{base_slug}_{uuid4().hex}.{ext}"
                filepath = os.path.join(app.config['UPLOAD_FOLDER'], unique_name)
                file.save(filepath)

                # Generate thumbnail
                try:
                    thumb_dir = os.path.join(app.config['UPLOAD_FOLDER'], 'thumbs')
                    os.makedirs(thumb_dir, exist_ok=True)
                    thumb_path = os.path.join(thumb_dir, unique_name)
                    with Image.open(filepath) as im:
                        im = im.convert('RGB')
                        im.thumbnail((400, 400))
                        im.save(thumb_path, format='JPEG', quality=85)
                except Exception as e:
                    print('Thumbnail generation failed:', e)

                db.session.add(ImageAttachment(household_id=session.get('household_id'), filename=unique_name, action_item_id=action.id, caption=request.form.get('image_description')))

        db.session.commit()
        log_activity(session.get('user_id'), 'edit_action', f"Updated: {action.title}")

        acting_user_id = session.get('user_id')
        newly_added_ids = {c.id for c in action.collaborators} - previous_collaborator_ids
        for collaborator_id in newly_added_ids:
            if collaborator_id != acting_user_id:
                send_push_to_user(collaborator_id, 'New task assigned', action.title, url=f"/action/{action.id}/edit")

        flash("Action updated.", "success")
        return redirect(url_for('kanban'))

    hid = session.get('household_id')
    all_assets = Asset.query.filter_by(household_id=hid).all()
    all_supplies = Supply.query.filter_by(household_id=hid).all()
    all_projects = Project.query.filter_by(household_id=hid, is_deleted=False).order_by(Project.name).all() if hid else []
    all_actions = ActionItem.query.filter_by(household_id=hid, is_deleted=False).order_by(ActionItem.title).all() if hid else []
    return render_template('action_edit.html', action=action, all_assets=all_assets, all_supplies=all_supplies, all_projects=all_projects, all_actions=all_actions)

@app.route('/action/<int:id>/delete', methods=['POST'])
def delete_action(id):
    action = db.session.get(ActionItem, id)
    if action and action.household_id == session.get('household_id'):
        action.is_deleted = True
        action.deleted_at = get_local_now()
        db.session.commit()
        flash(f"Task '{action.title}' deleted.", "success")
    return redirect(request.referrer or url_for('kanban'))

@app.route('/api/update_status/<int:item_id>', methods=['POST'])
def update_status(item_id):
    action = db.session.get(ActionItem, item_id)
    new_status = request.get_json().get('status')
    respawned = False # Default value
    if new_status in ['icebox', 'ready', 'in_progress', 'blocked', 'done']:
        if action.status != new_status:
            action.status = new_status
            action.status_changed_at = get_local_now()
        if new_status == 'done':
            action.completed_at = get_local_now()
            action.owner_user_id = session.get('user_id')
            log_activity(session.get('user_id'), 'completed_task', f"Finished: {action.title}")

            if action.is_recurring:
                new_due = calculate_next_due_date(action.due_date or get_local_now(), action.recur_interval, action.recur_unit)
                
                sort_order = 0
                if action.project_id:
                    highest = ActionItem.query.filter_by(project_id=action.project_id).order_by(ActionItem.sort_order.desc()).first()
                    sort_order = (highest.sort_order + 1) if highest else 0

                new_action = ActionItem(
                    household_id=action.household_id,
                    title=action.title,
                    description=action.description,
                    item_type=action.item_type,
                    complexity_fib=action.complexity_fib,
                    time_estimate=action.time_estimate,
                    energy_level=action.energy_level,
                    context=action.context,
                    project_id=action.project_id,
                    is_recurring=True,
                    recur_interval=action.recur_interval,
                    recur_unit=action.recur_unit,
                    due_date=new_due,
                    status='icebox',
                    sort_order=sort_order
                )
                new_action.assets = action.assets
                new_action.supplies = action.supplies

                db.session.add(new_action)
                respawned = True
                log_activity(session.get('user_id'), 'recurrence_respawn', f"Scheduled next: {action.title} for {new_due.strftime('%Y-%m-%d')}")

        db.session.commit()
        return jsonify(success=True, respawned=respawned)
    return jsonify(success=False), 400

@app.route('/icebox', methods=['GET', 'POST'])
def icebox_view():
    hid = session.get('household_id')

    if request.method == 'POST':
        task_ids = request.form.getlist('task_ids')
        selected_tasks = ActionItem.query.filter(
            ActionItem.id.in_(task_ids),
            ActionItem.household_id == hid,
            ActionItem.status == 'icebox',
            ActionItem.is_deleted == False
        ).all() if task_ids else []

        if request.form.get('bulk_action') == 'assign_project':
            project_id = request.form.get('project_id', type=int)
            project = db.session.get(Project, project_id) if project_id else None
            if not project or project.household_id != hid or project.is_deleted:
                flash('Select an active project before assigning tasks.', 'danger')
            elif not selected_tasks:
                flash('Select at least one Icebox task to assign.', 'warning')
            else:
                default_phase = get_default_project_phase(project.id)
                highest = ActionItem.query.filter_by(project_id=project.id, phase_id=default_phase.id).order_by(ActionItem.sort_order.desc()).first()
                next_sort_order = (highest.sort_order + 1) if highest else 0
                for task in selected_tasks:
                    task.project_id = project.id
                    task.phase_id = default_phase.id
                    task.sort_order = next_sort_order
                    next_sort_order += 1
                db.session.commit()
                flash(f"Added {len(selected_tasks)} tasks to '{project.name}'.", 'success')
                log_activity(session.get('user_id'), 'bulk_assign_project', f"Added {len(selected_tasks)} Icebox tasks to {project.name}.")
        elif selected_tasks:
            ActionItem.query.filter(ActionItem.id.in_([task.id for task in selected_tasks]))\
                .update({ActionItem.status: 'ready'}, synchronize_session=False)
            db.session.commit()
            flash(f"Moved {len(selected_tasks)} tasks to the 'Ready' column on the board.", "success")
            log_activity(session.get('user_id'), 'bulk_move_to_ready', f"Moved {len(selected_tasks)} tasks from Icebox to Ready.")
        else:
            flash('Select at least one Icebox task.', 'warning')
        return redirect(url_for('icebox_view'))

    # GET request
    icebox_items = ActionItem.query.filter_by(household_id=hid, status='icebox', is_deleted=False).all()

    project_tasks = [t for t in icebox_items if t.project]
    non_project_tasks = [t for t in icebox_items if not t.project]

    project_groups_dict = {}
    for task in project_tasks:
        project_groups_dict.setdefault(task.project, []).append(task)

    for p in project_groups_dict:
        project_groups_dict[p].sort(key=lambda item: item.sort_order or 0)

    sorted_project_groups = sorted(project_groups_dict.items(), key=lambda x: x[0].name.lower())

    non_project_tasks_by_context = {}
    for task in non_project_tasks:
        ctx = task.context if (task.context and task.context.strip()) else '@general'
        non_project_tasks_by_context.setdefault(ctx, []).append(task)

    sorted_context_groups = sorted(non_project_tasks_by_context.items(), key=lambda x: x[0].lower())

    return render_template('icebox.html',
                           icebox_items=icebox_items,
                           project_groups=sorted_project_groups,
                           non_project_context_groups=sorted_context_groups)

@app.route('/review')
def review():
    hid = session.get('household_id')
    now = get_local_now()
    active_statuses = ['icebox', 'ready', 'in_progress', 'blocked', 'waiting']
    active_tasks = ActionItem.query.filter(
        ActionItem.household_id == hid,
        ActionItem.status.in_(active_statuses),
        ActionItem.is_deleted == False
    )

    unassigned_tasks = active_tasks.filter(
        db.or_(ActionItem.project_id.is_(None), ActionItem.owner_user_id.is_(None))
    ).order_by(ActionItem.due_date.asc().nullslast(), ActionItem.created_at.desc()).all()
    overdue_tasks = active_tasks.filter(
        ActionItem.due_date.isnot(None),
        ActionItem.due_date < now
    ).order_by(ActionItem.due_date.asc()).all()
    blocked_tasks = active_tasks.filter_by(status='blocked').order_by(ActionItem.due_date.asc().nullslast()).all()
    waiting_tasks = active_tasks.filter_by(status='waiting').order_by(ActionItem.due_date.asc().nullslast()).all()
    icebox_tasks = active_tasks.filter_by(status='icebox').order_by(ActionItem.created_at.asc()).all()

    return render_template(
        'review.html',
        unassigned_tasks=unassigned_tasks,
        overdue_tasks=overdue_tasks,
        blocked_tasks=blocked_tasks,
        waiting_tasks=waiting_tasks,
        icebox_tasks=icebox_tasks
    )

@app.route('/dashboard')
def dashboard(): # User's summary with today's actions from the log
    today = get_local_now().date()
    activity = ActivityLog.query.filter(ActivityLog.timestamp >= today).order_by(ActivityLog.timestamp.desc()).all()
    completions = ActionItem.query.filter(ActionItem.completed_at >= today).count()

    return render_template('dashboard.html', activity=activity, today_completions=completions)

@app.route('/admin', methods=['GET', 'POST'])
@app.route('/settings', methods=['GET', 'POST'])
def settings_view():
    hid = session.get('household_id')
    current_user = db.session.get(User, session.get('user_id'))
    if not current_user or current_user.role != 'admin':
        flash('Administrator access is required.', 'danger')
        return redirect(url_for('dashboard'))
    
    if request.method == 'POST':
        form_name = request.form.get('form_name')
        if form_name == 'ui_settings':
            dismiss_time = request.form.get('flash_dismiss_time', '2000')
            setting = db.session.get(Setting, 'flash_dismiss_time') or Setting(key='flash_dismiss_time')
            setting.value = dismiss_time
            db.session.add(setting)
            db.session.commit()
            flash('UI settings updated.', 'success')
            return redirect(url_for('settings_view'))
        if form_name == 'staleness_settings':
            enabled_setting = db.session.get(Setting, 'ready_staleness_enabled') or Setting(key='ready_staleness_enabled')
            enabled_setting.value = 'true' if 'ready_staleness_enabled' in request.form else 'false'
            db.session.add(enabled_setting)
            try:
                days_val = max(1, int(request.form.get('ready_staleness_days', 2)))
            except ValueError:
                days_val = 2
            days_setting = db.session.get(Setting, 'ready_staleness_days') or Setting(key='ready_staleness_days')
            days_setting.value = str(days_val)
            db.session.add(days_setting)
            db.session.commit()
            flash('Ready task staleness settings updated.', 'success')
            return redirect(url_for('settings_view'))
        if form_name == 'feature_descriptions':
            setting = db.session.get(Setting, 'show_feature_descriptions') or Setting(key='show_feature_descriptions')
            setting.value = 'true' if 'show_feature_descriptions' in request.form else 'false'
            db.session.add(setting)
            db.session.commit()
            flash('Feature descriptions updated.', 'success')
            return redirect(url_for('settings_view'))
        if form_name == 'inspirational_quotes':
            mode = request.form.get('inspirational_quotes_mode', 'random')
            if mode not in ('random', 'next'):
                mode = 'random'
            try:
                interval = max(5, min(3600, int(request.form.get('inspirational_quotes_interval', 30))))
            except (TypeError, ValueError):
                interval = 30
            values = {
                'inspirational_quotes_enabled': 'true' if 'inspirational_quotes_enabled' in request.form else 'false',
                'inspirational_quotes_interval': str(interval),
                'inspirational_quotes_mode': mode,
            }
            for key, value in values.items():
                setting = db.session.get(Setting, key) or Setting(key=key)
                setting.value = value
                db.session.add(setting)
            history_setting = db.session.get(Setting, 'inspirational_quotes_random_history')
            if history_setting:
                history_setting.value = '[]'
            else:
                db.session.add(Setting(key='inspirational_quotes_random_history', value='[]'))
            last_setting = db.session.get(Setting, 'inspirational_quotes_last_id')
            if last_setting:
                last_setting.value = '0'
            else:
                db.session.add(Setting(key='inspirational_quotes_last_id', value='0'))
            db.session.commit()
            flash('Inspirational quote settings updated.', 'success')
            return redirect(url_for('settings_view'))
        if form_name == 'task_defaults':
            household = db.session.get(Household, hid)
            if not household:
                flash('Household settings are unavailable.', 'danger')
                return redirect(url_for('settings_view'))
            try:
                household.default_task_time_estimate = max(0, int(request.form.get('default_task_time_estimate', 15)))
                household.default_task_due_days = max(0, int(request.form.get('default_task_due_days', 14)))
                household.default_task_energy_level = request.form.get('default_task_energy_level', 'Low')
            except ValueError:
                flash('Time estimate and due date offset must be whole numbers.', 'danger')
                return redirect(url_for('settings_view'))
            db.session.commit()
            flash('Default task values updated.', 'success')
            return redirect(url_for('settings_view'))
        if form_name == 'push_reminder_settings':
            time_str = request.form.get('push_reminder_time', '07:00')
            try:
                hour, minute = (int(part) for part in time_str.split(':'))
                if not (0 <= hour <= 23 and 0 <= minute <= 59):
                    raise ValueError
            except (ValueError, AttributeError):
                flash('Enter a valid reminder time.', 'danger')
                return redirect(url_for('settings_view'))

            values = {
                'push_reminder_enabled': 'true' if 'push_reminder_enabled' in request.form else 'false',
                'push_reminder_time': f"{hour:02d}:{minute:02d}",
                'push_reminder_title': (request.form.get('push_reminder_title') or '').strip() or PUSH_REMINDER_DEFAULTS['push_reminder_title'],
                'push_reminder_body': (request.form.get('push_reminder_body') or '').strip() or PUSH_REMINDER_DEFAULTS['push_reminder_body']
            }
            for key, value in values.items():
                setting = db.session.get(Setting, key) or Setting(key=key)
                setting.value = value
                db.session.add(setting)
            db.session.commit()
            flash('Push reminder settings updated.', 'success')
            return redirect(url_for('settings_view'))

    # Data for System Stats
    active_lists_count = 0
    if hid:
        active_lists_count = HouseholdList.query.filter_by(household_id=hid, is_deleted=False).count()

    # Data for Admin Actions
    purgeable_lists_count = 0
    purgeable_items_count = 0
    if hid:
        purge_cutoff = get_local_now() - timedelta(days=30)
        purgeable_lists_count = HouseholdList.query.filter(
            HouseholdList.household_id == hid,
            HouseholdList.is_deleted == True,
            HouseholdList.deleted_at <= purge_cutoff
        ).count()
        purgeable_items_count = ListItem.query.filter(
            ListItem.household_id == hid,
            ListItem.is_deleted == True,
            ListItem.deleted_at <= purge_cutoff
        ).count()

    # Image stats
    total_images = 0
    active_images = 0
    total_storage_bytes = 0
    if hid:
        total_images = ImageAttachment.query.filter_by(household_id=hid).count()
        # active images = attached to projects that are not completed and not deleted
        active_images = db.session.query(ImageAttachment).join(Project, ImageAttachment.project_id == Project.id).filter(
            ImageAttachment.household_id == hid,
            Project.status != 'completed',
            Project.is_deleted == False
        ).count()

        # Calculate total storage by summing file sizes for attachments (include thumbnails if present)
        attachments = ImageAttachment.query.filter_by(household_id=hid).all()
        for att in attachments:
            fpath = os.path.join(app.config['UPLOAD_FOLDER'], att.filename)
            if os.path.exists(fpath):
                total_storage_bytes += os.path.getsize(fpath)
            thumb = os.path.join(app.config['UPLOAD_FOLDER'], 'thumbs', att.filename)
            if os.path.exists(thumb):
                total_storage_bytes += os.path.getsize(thumb)

    health = get_health_status()

    # Format storage into human-friendly string
    def sizeof_fmt(num, suffix='B'):
        for unit in ['','K','M','G','T','P']:
            if abs(num) < 1024.0:
                return f"{num:3.1f}{unit}{suffix}"
            num /= 1024.0
        return f"{num:.1f}P{suffix}"

    total_storage = sizeof_fmt(total_storage_bytes)

    overview = {
        'open_tasks': 0,
        'ready_tasks': 0,
        'overdue_tasks': 0,
        'active_projects': 0,
        'completed_tasks': 0,
        'completed_projects': 0,
        'unprocessed_inbox_items': 0,
        'has_today_activity': False,
        'average_tasks_completed': 0,
        'average_time_spent': 0,
        'average_points': 0,
        'active_users_today': 0,
    }
    if hid:
        active_tasks = ActionItem.query.filter(
            ActionItem.household_id == hid,
            ActionItem.is_deleted == False,
            ActionItem.status.notin_(['done', 'archived'])
        )
        today = get_local_now().date()
        today_start = datetime(today.year, today.month, today.day)
        tomorrow_start = today_start + timedelta(days=1)
        completed_today = ActionItem.query.filter(
            ActionItem.household_id == hid,
            ActionItem.is_deleted == False,
            ActionItem.completed_at >= today_start,
            ActionItem.completed_at < tomorrow_start
        ).all()
        user_activity = {}
        for task in completed_today:
            if task.owner_user_id is None:
                continue
            user_stats = user_activity.setdefault(task.owner_user_id, {'tasks': 0, 'minutes': 0, 'points': 0})
            user_stats['tasks'] += 1
            user_stats['minutes'] += task.time_estimate or 0
            user_stats['points'] += task.complexity_fib or 0

        overview.update({
            'open_tasks': active_tasks.count(),
            'ready_tasks': active_tasks.filter_by(status='ready').count(),
            'overdue_tasks': active_tasks.filter(
                ActionItem.due_date != None,
                ActionItem.due_date < today_start
            ).count(),
            'active_projects': Project.query.filter_by(household_id=hid, status='active', is_deleted=False).count(),
            'completed_tasks': ActionItem.query.filter(
                ActionItem.household_id == hid,
                ActionItem.completed_at != None
            ).count(),
            'completed_projects': Project.query.filter(
                Project.household_id == hid,
                Project.completed_at != None
            ).count(),
            'unprocessed_inbox_items': InboxItem.query.filter_by(household_id=hid, processed_at=None).count(),
            'has_today_activity': bool(completed_today),
            'active_users_today': len(user_activity),
        })
        if user_activity:
            active_user_count = len(user_activity)
            overview['average_tasks_completed'] = sum(stats['tasks'] for stats in user_activity.values()) / active_user_count
            overview['average_time_spent'] = sum(stats['minutes'] for stats in user_activity.values()) / active_user_count
            overview['average_points'] = sum(stats['points'] for stats in user_activity.values()) / active_user_count

    return render_template('settings.html',
                           active_lists_count=active_lists_count,
                           purgeable_lists_count=purgeable_lists_count,
                           purgeable_items_count=purgeable_items_count,
                           health=health,
                           total_images=total_images,
                           active_images=active_images,
                           total_storage_bytes=total_storage_bytes,
                           total_storage=total_storage,
                           overview=overview,
                           push_reminder=get_push_reminder_settings(),
                           inspirational_quotes_list=InspirationalQuote.query.filter_by(household_id=hid).order_by(InspirationalQuote.sort_order.asc(), InspirationalQuote.id.asc()).all() if hid else [])

@app.route('/api/inspirational-quote')
def inspirational_quote_api():
    hid = session.get('household_id')
    settings = get_inspirational_quote_settings()
    if not settings['inspirational_quotes_enabled'] or not hid:
        return jsonify({'enabled': False, 'text': None})
    quote = select_inspirational_quote(hid)
    if not quote:
        return jsonify({'enabled': True, 'text': None})
    return jsonify({
        'enabled': True,
        'text': quote.text,
        'interval': settings['inspirational_quotes_interval']
    })

@app.route('/settings/inspirational-quotes/add', methods=['POST'])
def add_inspirational_quote():
    current_user = db.session.get(User, session.get('user_id'))
    if not current_user or current_user.role != 'admin':
        flash('Administrator access is required.', 'danger')
        return redirect(url_for('dashboard'))
    hid = session.get('household_id')
    text = (request.form.get('text') or '').strip()
    if not hid or not text:
        flash('Enter a quote before saving.', 'danger')
        return redirect(url_for('settings_view'))
    if len(text) > 500:
        flash('Quotes must be 500 characters or fewer.', 'danger')
        return redirect(url_for('settings_view'))
    last_quote = InspirationalQuote.query.filter_by(household_id=hid).order_by(InspirationalQuote.sort_order.desc()).first()
    sort_order = (last_quote.sort_order + 1) if last_quote else 0
    db.session.add(InspirationalQuote(household_id=hid, text=text, sort_order=sort_order))
    db.session.commit()
    flash('Inspirational quote added.', 'success')
    return redirect(url_for('settings_view'))

@app.route('/settings/inspirational-quotes/<int:id>/edit', methods=['POST'])
def edit_inspirational_quote(id):
    current_user = db.session.get(User, session.get('user_id'))
    if not current_user or current_user.role != 'admin':
        flash('Administrator access is required.', 'danger')
        return redirect(url_for('dashboard'))
    hid = session.get('household_id')
    quote = db.session.get(InspirationalQuote, id)
    if not quote or quote.household_id != hid:
        flash('Quote not found.', 'danger')
        return redirect(url_for('settings_view'))
    text = (request.form.get('text') or '').strip()
    if not text:
        flash('Quote text cannot be empty.', 'danger')
        return redirect(url_for('settings_view'))
    if len(text) > 500:
        flash('Quotes must be 500 characters or fewer.', 'danger')
        return redirect(url_for('settings_view'))
    quote.text = text
    db.session.commit()
    flash('Inspirational quote updated.', 'success')
    return redirect(url_for('settings_view'))

@app.route('/settings/inspirational-quotes/<int:id>/move', methods=['POST'])
def move_inspirational_quote(id):
    current_user = db.session.get(User, session.get('user_id'))
    if not current_user or current_user.role != 'admin':
        flash('Administrator access is required.', 'danger')
        return redirect(url_for('dashboard'))
    hid = session.get('household_id')
    quote = db.session.get(InspirationalQuote, id)
    if not quote or quote.household_id != hid:
        flash('Quote not found.', 'danger')
        return redirect(url_for('settings_view'))
    direction = request.form.get('direction')
    quotes = InspirationalQuote.query.filter_by(household_id=hid).order_by(
        InspirationalQuote.sort_order.asc(),
        InspirationalQuote.id.asc()
    ).all()
    index = next((i for i, item in enumerate(quotes) if item.id == quote.id), None)
    swap_index = index - 1 if direction == 'up' else index + 1 if direction == 'down' else None
    if index is not None and swap_index is not None and 0 <= swap_index < len(quotes):
        quotes[index].sort_order, quotes[swap_index].sort_order = quotes[swap_index].sort_order, quotes[index].sort_order
        db.session.commit()
    return redirect(url_for('settings_view'))

@app.route('/settings/inspirational-quotes/<int:id>/delete', methods=['POST'])
def delete_inspirational_quote(id):
    current_user = db.session.get(User, session.get('user_id'))
    if not current_user or current_user.role != 'admin':
        flash('Administrator access is required.', 'danger')
        return redirect(url_for('dashboard'))
    hid = session.get('household_id')
    quote = db.session.get(InspirationalQuote, id)
    if not quote or quote.household_id != hid:
        flash('Quote not found.', 'danger')
        return redirect(url_for('settings_view'))
    db.session.delete(quote)
    db.session.commit()
    flash('Inspirational quote deleted.', 'success')
    return redirect(url_for('settings_view'))

@app.route('/leaderboard')
def leaderboard():
    hid = session.get('household_id')
    # Query all completed items, including those already archived, based on completion date.
    completed_items = ActionItem.query.filter(ActionItem.household_id == hid, ActionItem.completed_at != None).all()
    users = {u.id: u.name for u in User.query.filter_by(household_id=hid).all()}

    # Calculate daily points and task counts
    daily_time_spent = {}
    daily_scores = {}
    daily_task_counts = {}
    for item in completed_items:
        d_str = item.completed_at.date().isoformat()
        key = (item.owner_user_id, d_str)
        daily_time_spent[key] = daily_time_spent.get(key, 0) + (item.time_estimate or 0)
        daily_scores[key] = daily_scores.get(key, 0) + item.complexity_fib
        daily_task_counts[key] = daily_task_counts.get(key, 0) + 1

    today_str = get_local_now().date().isoformat()

    # Today's points and tasks
    todays_time_spent = [{'name': users.get(uid, 'Unknown'), 'minutes': minutes}
                     for (uid, d_str), minutes in daily_time_spent.items() if d_str == today_str]
    todays_time_spent.sort(key=lambda x: x['minutes'], reverse=True)

    todays_points = [{'name': users.get(uid, 'Unknown'), 'points': pts}
                     for (uid, d_str), pts in daily_scores.items() if d_str == today_str]
    todays_points.sort(key=lambda x: x['points'], reverse=True)

    todays_tasks_completed = [{'name': users.get(uid, 'Unknown'), 'count': count}
                              for (uid, d_str), count in daily_task_counts.items() if d_str == today_str]
    todays_tasks_completed.sort(key=lambda x: x['count'], reverse=True)

    # Top 20 lists for all time (per day)
    all_time_spent = [{'name': users.get(uid, 'Unknown'), 'date': datetime.strptime(d_str, '%Y-%m-%d').date(), 'minutes': minutes}
                  for (uid, d_str), minutes in daily_time_spent.items()]
    top_20_time_spent = sorted(all_time_spent, key=lambda x: x['minutes'], reverse=True)[:20]

    all_scores = [{'name': users.get(uid, 'Unknown'), 'date': datetime.strptime(d_str, '%Y-%m-%d').date(), 'points': pts}
                  for (uid, d_str), pts in daily_scores.items()]
    top_20_point_totals = sorted(all_scores, key=lambda x: x['points'], reverse=True)[:20]

    all_task_counts = [{'name': users.get(uid, 'Unknown'), 'date': datetime.strptime(d_str, '%Y-%m-%d').date(), 'count': count}
                       for (uid, d_str), count in daily_task_counts.items()]
    top_20_task_counts = sorted(all_task_counts, key=lambda x: x['count'], reverse=True)[:20]

    return render_template('leaderboard.html',
                           todays_time_spent=todays_time_spent,
                           todays_points=todays_points,
                           todays_tasks_completed=todays_tasks_completed,
                           top_20_time_spent=top_20_time_spent,
                           top_20_point_totals=top_20_point_totals,
                           top_20_task_counts=top_20_task_counts)

@app.route('/calendar')
@app.route('/calendar/<int:year>/<int:month>')
@app.route('/calendar/<int:year>/<int:month>/<string:view_type>')
def calendar_view(year=None, month=None, view_type='grid'):
    today = get_local_now().date()
    if year is None or month is None:
        year = today.year
        month = today.month

    first_of_month = date(year, month, 1)
    # Calculate the last day of the current month
    last_day_of_month = date(year, month, calendar.monthrange(year, month)[1])

    prev_month_date = first_of_month - timedelta(days=1)
    # Calculate the first day of the next month
    next_month_date = last_day_of_month + timedelta(days=1)

    hid = session.get('household_id')
    all_actions_for_month = ActionItem.query.filter(
        ActionItem.household_id == hid,
        ActionItem.due_date >= first_of_month,
        ActionItem.due_date <= last_day_of_month # Filter up to the last day of the current month
    ).order_by(ActionItem.due_date.asc()).all() # Order by due date for list view

    cal = calendar.Calendar(firstweekday=6)
    weeks_raw = cal.monthdays2calendar(year, month)
    calendar_weeks = []

    for week_raw in weeks_raw:
        week = []
        for day_num, weekday in week_raw:
            in_month = day_num != 0
            day_events = []
            if in_month:
                current_dt = date(year, month, day_num)
                day_events = [a for a in all_actions_for_month if a.due_date and a.due_date.date() == current_dt]
            week.append({
                'day_num': day_num if day_num > 0 else "",
                'in_month': in_month,
                'is_today': in_month and today.year == year and today.month == month and today.day == day_num,
                'events': day_events
            })
        calendar_weeks.append(week)

    return render_template('calendar.html',
                           year=year, month=month, month_name=calendar.month_name[month],
                           calendar_weeks=calendar_weeks, all_actions_for_month=all_actions_for_month,
                           prev_year=prev_month_date.year, prev_month=prev_month_date.month,
                           next_year=next_month_date.year, next_month=next_month_date.month,
                           view_type=view_type)

@app.route('/export')
def export_data():
    import json
    data = {}
    for table in db.metadata.sorted_tables:
        rows = db.session.execute(table.select()).mappings().all()
        table_data = []
        for row in rows:
            row_dict = dict(row)
            for k, v in row_dict.items():
                if isinstance(v, datetime) or isinstance(v, date):
                    row_dict[k] = v.isoformat()
            table_data.append(row_dict)
        data[table.name] = table_data

    response = app.response_class(
        response=json.dumps(data, indent=2),
        status=200,
        mimetype='application/json'
    )
    response.headers["Content-Disposition"] = f"attachment; filename=gtd_backup_{get_local_now().strftime('%Y%m%d_%H%M%S')}.json"
    return response

@app.route('/import', methods=['POST'])
def import_data():
    import json
    if 'backup_file' not in request.files:
        flash('No file uploaded.', 'danger')
        return redirect(url_for('dashboard'))

    file = request.files['backup_file']
    if file.filename == '':
        flash('No file selected.', 'danger')
        return redirect(url_for('dashboard'))

    try:
        data = json.load(file)
        for table in reversed(db.metadata.sorted_tables):
            db.session.execute(table.delete())

        for table in db.metadata.sorted_tables:
            if table.name in data and data[table.name]:
                records = []
                for row in data[table.name]:
                    parsed_row = {}
                    for col in table.columns:
                        val = row.get(col.name)
                        if val and isinstance(col.type, db.DateTime):
                            val = datetime.fromisoformat(val)
                        parsed_row[col.name] = val
                    records.append(parsed_row)
                db.session.execute(table.insert(), records)

        db.session.commit()
        flash('Data restored successfully!', 'success')

        user = User.query.first()
        if user:
            session['user_id'] = user.id
            session['household_id'] = user.household_id
            log_activity(user.id, 'system_restore', 'Restored database from JSON backup.')

    except Exception as e:
        db.session.rollback()
        flash(f'Error restoring data: {str(e)}', 'danger')

    return redirect(url_for('dashboard'))

@app.route('/admin/purge', methods=['POST'])
def admin_purge():
    user = db.session.get(User, session.get('user_id'))
    if user and user.role == 'admin':
        cutoff = get_local_now() - timedelta(days=30)
        items_deleted = ListItem.query.filter(ListItem.is_deleted == True, ListItem.deleted_at <= cutoff).delete()
        lists_deleted = HouseholdList.query.filter(HouseholdList.is_deleted == True, HouseholdList.deleted_at <= cutoff).delete()
        db.session.commit()
        log_activity(user.id, 'admin_purge', f"Hard purged {lists_deleted} lists and {items_deleted} items.")
        flash(f'Purge complete: {lists_deleted} lists and {items_deleted} items permanently removed.', 'success')
    else:
        flash('Unauthorized access.', 'danger')
    return redirect(url_for('dashboard'))

@app.route('/routines')
def manage_routines():
    hid = session.get('household_id')
    routines = Routine.query.filter_by(household_id=hid, is_deleted=False).order_by(
        Routine.schedule_type, Routine.name
    ).all()
    today = get_local_now().date()
    routine_data = []
    for routine in routines:
        active_steps = [step for step in routine.steps if not step.is_deleted]
        completed_count = RoutineCompletion.query.filter_by(
            household_id=hid,
            routine_id=routine.id,
            completion_date=today
        ).count()
        routine_data.append({
            'routine': routine,
            'active_steps': active_steps,
            'completed_count': min(completed_count, len(active_steps)),
            'total_count': len(active_steps)
        })
    return render_template('routines.html', routine_data=routine_data)

@app.route('/routines/create', methods=['POST'])
def create_routine():
    hid = session.get('household_id')
    name = (request.form.get('name') or '').strip()
    if not name:
        flash("A routine name is required.", "danger")
        return redirect(url_for('manage_routines'))
    schedule_type = request.form.get('schedule_type', 'morning')
    if schedule_type not in {'morning', 'evening', 'custom'}:
        schedule_type = 'morning'
    routine = Routine(
        household_id=hid,
        owner_id=session['user_id'],
        name=name,
        description=(request.form.get('description') or '').strip() or None,
        schedule_type=schedule_type,
        reset_time=request.form.get('reset_time') if schedule_type == 'custom' else None
    )
    db.session.add(routine)
    db.session.commit()
    flash(f"Routine '{routine.name}' created.", "success")
    return redirect(url_for('routine_detail', id=routine.id))

@app.route('/routines/<int:id>')
def routine_detail(id):
    routine = db.session.get(Routine, id)
    if not routine or routine.household_id != session.get('household_id') or routine.is_deleted:
        flash("Routine not found.", "danger")
        return redirect(url_for('manage_routines'))
    today = get_local_now().date()
    completed_ids = {
        completion.routine_step_id for completion in RoutineCompletion.query.filter_by(
            household_id=session.get('household_id'),
            routine_id=routine.id,
            completion_date=today
        ).all()
    }
    return render_template('routine_detail.html', routine=routine, completed_ids=completed_ids, today=today)

@app.route('/routines/<int:id>/edit', methods=['POST'])
def edit_routine(id):
    routine = db.session.get(Routine, id)
    if not routine or routine.household_id != session.get('household_id'):
        flash("Routine not found.", "danger")
        return redirect(url_for('manage_routines'))
    name = (request.form.get('name') or '').strip()
    if not name:
        flash("A routine name is required.", "danger")
        return redirect(url_for('routine_detail', id=id))
    schedule_type = request.form.get('schedule_type', 'morning')
    if schedule_type not in {'morning', 'evening', 'custom'}:
        schedule_type = 'morning'
    routine.name = name
    routine.description = (request.form.get('description') or '').strip() or None
    routine.schedule_type = schedule_type
    routine.reset_time = request.form.get('reset_time') if schedule_type == 'custom' else None
    db.session.commit()
    flash("Routine updated.", "success")
    return redirect(url_for('routine_detail', id=id))

@app.route('/routines/<int:id>/delete', methods=['POST'])
def delete_routine(id):
    routine = db.session.get(Routine, id)
    if not routine or routine.household_id != session.get('household_id'):
        flash("Routine not found.", "danger")
        return redirect(url_for('manage_routines'))
    routine.is_deleted = True
    routine.deleted_at = get_local_now()
    db.session.commit()
    flash(f"Routine '{routine.name}' deleted.", "success")
    return redirect(url_for('manage_routines'))

@app.route('/routines/<int:id>/reset', methods=['POST'])
def reset_routine(id):
    routine = db.session.get(Routine, id)
    if not routine or routine.household_id != session.get('household_id'):
        flash("Routine not found.", "danger")
        return redirect(url_for('manage_routines'))
    today = get_local_now().date()
    RoutineCompletion.query.filter_by(
        household_id=session.get('household_id'),
        routine_id=routine.id,
        completion_date=today
    ).delete()
    db.session.commit()
    flash("Today's routine progress was reset.", "success")
    return redirect(url_for('routine_detail', id=id))

@app.route('/routines/<int:id>/steps', methods=['POST'])
def add_routine_step(id):
    routine = db.session.get(Routine, id)
    if not routine or routine.household_id != session.get('household_id'):
        flash("Routine not found.", "danger")
        return redirect(url_for('manage_routines'))
    title = (request.form.get('title') or '').strip()
    if not title:
        flash("A step title is required.", "danger")
        return redirect(url_for('routine_detail', id=id))
    highest = RoutineStep.query.filter_by(routine_id=id, is_deleted=False).order_by(
        RoutineStep.sort_order.desc()
    ).first()
    step = RoutineStep(
        household_id=session.get('household_id'),
        routine_id=id,
        title=title,
        notes=(request.form.get('notes') or '').strip() or None,
        sort_order=(highest.sort_order + 1) if highest else 0
    )
    db.session.add(step)
    db.session.flush()

    for file in request.files.getlist('images'):
        if not file.filename:
            continue
        ext = secure_filename(file.filename).rsplit('.', 1)[-1].lower()
        if ext not in {'png', 'jpg', 'jpeg', 'gif', 'webp'}:
            continue
        os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
        unique_name = f"routine_{step.id}_{uuid4().hex}.{ext}"
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], unique_name)
        file.save(filepath)
        try:
            thumb_dir = os.path.join(app.config['UPLOAD_FOLDER'], 'thumbs')
            os.makedirs(thumb_dir, exist_ok=True)
            with Image.open(filepath) as im:
                im = im.convert('RGB')
                im.thumbnail((400, 400))
                im.save(os.path.join(thumb_dir, unique_name), format='JPEG', quality=85)
        except Exception as error:
            print('Routine step thumbnail generation failed:', error)
        db.session.add(RoutineStepImage(
            household_id=session.get('household_id'),
            routine_step_id=step.id,
            filename=unique_name,
            caption=(request.form.get('image_description') or '').strip() or None
        ))
    db.session.commit()
    flash("Routine step added.", "success")
    return redirect(url_for('routine_detail', id=id))

@app.route('/routines/<int:routine_id>/steps/<int:step_id>/edit', methods=['POST'])
def edit_routine_step(routine_id, step_id):
    routine = db.session.get(Routine, routine_id)
    step = db.session.get(RoutineStep, step_id)
    if not routine or not step or routine.household_id != session.get('household_id') or step.routine_id != routine.id:
        flash("Routine step not found.", "danger")
        return redirect(url_for('manage_routines'))
    title = (request.form.get('title') or '').strip()
    if not title:
        flash("A step title is required.", "danger")
        return redirect(url_for('routine_detail', id=routine_id))
    step.title = title
    step.notes = (request.form.get('notes') or '').strip() or None

    for file in request.files.getlist('images'):
        if not file.filename:
            continue
        ext = secure_filename(file.filename).rsplit('.', 1)[-1].lower()
        if ext not in {'png', 'jpg', 'jpeg', 'gif', 'webp'}:
            continue
        os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
        unique_name = f"routine_{step.id}_{uuid4().hex}.{ext}"
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], unique_name)
        file.save(filepath)
        try:
            thumb_dir = os.path.join(app.config['UPLOAD_FOLDER'], 'thumbs')
            os.makedirs(thumb_dir, exist_ok=True)
            with Image.open(filepath) as im:
                im = im.convert('RGB')
                im.thumbnail((400, 400))
                im.save(os.path.join(thumb_dir, unique_name), format='JPEG', quality=85)
        except Exception as error:
            print('Routine step thumbnail generation failed:', error)
        db.session.add(RoutineStepImage(
            household_id=session.get('household_id'),
            routine_step_id=step.id,
            filename=unique_name,
            caption=(request.form.get('image_description') or '').strip() or None
        ))
    db.session.commit()
    flash("Routine step updated.", "success")
    return redirect(url_for('routine_detail', id=routine_id))

@app.route('/routines/<int:routine_id>/steps/<int:step_id>/toggle', methods=['POST'])
def toggle_routine_step(routine_id, step_id):
    routine = db.session.get(Routine, routine_id)
    step = db.session.get(RoutineStep, step_id)
    if not routine or not step or routine.household_id != session.get('household_id') or step.routine_id != routine.id:
        return jsonify(success=False), 404
    today = get_local_now().date()
    completion = RoutineCompletion.query.filter_by(
        household_id=session.get('household_id'),
        routine_id=routine_id,
        routine_step_id=step_id,
        completion_date=today
    ).first()
    if completion:
        db.session.delete(completion)
        is_checked = False
    else:
        db.session.add(RoutineCompletion(
            household_id=session.get('household_id'),
            routine_id=routine_id,
            routine_step_id=step_id,
            completion_date=today
        ))
        is_checked = True
    db.session.commit()
    return jsonify(success=True, is_checked=is_checked)

@app.route('/routines/<int:routine_id>/steps/<int:step_id>/delete', methods=['POST'])
def delete_routine_step(routine_id, step_id):
    routine = db.session.get(Routine, routine_id)
    step = db.session.get(RoutineStep, step_id)
    if not routine or not step or routine.household_id != session.get('household_id') or step.routine_id != routine.id:
        flash("Routine step not found.", "danger")
        return redirect(url_for('manage_routines'))
    step.is_deleted = True
    step.deleted_at = get_local_now()
    db.session.commit()
    flash("Routine step deleted.", "success")
    return redirect(url_for('routine_detail', id=routine_id))

@app.route('/routines/<int:id>/reorder', methods=['POST'])
def reorder_routine(id):
    routine = db.session.get(Routine, id)
    if not routine or routine.household_id != session.get('household_id'):
        return jsonify(success=False), 404
    for data in request.json.get('order', []):
        step = db.session.get(RoutineStep, int(data['id']))
        if step and step.routine_id == id:
            step.sort_order = int(data['sort_order'])
    db.session.commit()
    return jsonify(success=True)

@app.route('/routines/<int:routine_id>/steps/<int:step_id>/images/<int:image_id>/delete', methods=['POST'])
def delete_routine_step_image(routine_id, step_id, image_id):
    routine = db.session.get(Routine, routine_id)
    step = db.session.get(RoutineStep, step_id)
    image = db.session.get(RoutineStepImage, image_id)
    if not routine or not step or not image or routine.household_id != session.get('household_id') or step.routine_id != routine.id or image.routine_step_id != step.id:
        flash("Routine step image not found.", "danger")
        return redirect(url_for('manage_routines'))
    for path in (
        os.path.join(app.config['UPLOAD_FOLDER'], image.filename),
        os.path.join(app.config['UPLOAD_FOLDER'], 'thumbs', image.filename)
    ):
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError as error:
            print('Failed to remove routine step image:', error)
    db.session.delete(image)
    db.session.commit()
    flash("Routine step image deleted.", "success")
    return redirect(url_for('routine_detail', id=routine_id))

@app.route('/lists')
def manage_lists():
    hid = session.get('household_id')
    q = request.args.get('q', '').strip()
    tag = request.args.get('tag', '').strip()
    sort_by = request.args.get('sort', 'newest')

    unassigned_items = ListItem.query.filter_by(household_id=hid, list_id=None, is_deleted=False).order_by(ListItem.sort_order).all()

    query = HouseholdList.query.filter_by(household_id=hid, is_deleted=False)

    if q:
        query = query.filter((HouseholdList.name.contains(q)) | (HouseholdList.description.contains(q)))
    if tag:
        query = query.filter(HouseholdList.tags.contains(tag))

    if sort_by == 'newest':
        query = query.order_by(HouseholdList.created_at.desc())
    elif sort_by == 'oldest':
        query = query.order_by(HouseholdList.created_at.asc())
    elif sort_by == 'name':
        query = query.order_by(HouseholdList.name.asc())

    lists = query.all()
    return render_template('lists.html', lists=lists, unassigned_items=unassigned_items)

@app.route('/lists/create', methods=['POST'])
def create_list():
    hid = session.get('household_id')
    new_list = HouseholdList(
        household_id=hid,
        owner_id=session['user_id'],
        name=request.form.get('name'),
        description=request.form.get('description'),
        tags=request.form.get('tags'),
        location_context=format_context(request.form.get('location_context'), default=None)
    )
    db.session.add(new_list)
    db.session.commit()
    return redirect(url_for('view_list', id=new_list.id))

@app.route('/lists/<int:id>')
def view_list(id):
    household_list = db.session.get(HouseholdList, id)
    if household_list.is_deleted:
        flash("This list has been deleted.", "danger")
        return redirect(url_for('manage_lists'))
    return render_template('list_detail.html', household_list=household_list)

@app.route('/lists/<int:id>/edit', methods=['POST'])
def edit_list(id):
    household_list = db.session.get(HouseholdList, id)
    household_list.name = request.form.get('name')
    household_list.description = request.form.get('description')
    household_list.tags = request.form.get('tags')
    household_list.location_context = format_context(request.form.get('location_context'), default=None)
    db.session.commit()
    flash('List updated.', 'success')
    return redirect(url_for('view_list', id=id))

@app.route('/lists/<int:id>/delete', methods=['POST'])
def delete_list(id):
    household_list = db.session.get(HouseholdList, id)
    household_list.is_deleted = True
    household_list.deleted_at = get_local_now()
    db.session.commit()
    flash(f"List '{household_list.name}' deleted.", "success")
    return redirect(url_for('manage_lists'))

@app.route('/lists/items/add_unassigned', methods=['POST'])
def add_unassigned_list_item():
    hid = session.get('household_id')
    content = request.form.get('content')
    if content:
        highest = ListItem.query.filter_by(household_id=hid, list_id=None).order_by(ListItem.sort_order.desc()).first()
        next_order = (highest.sort_order + 1) if highest else 0

        new_item = ListItem(household_id=hid, list_id=None, content=content, sort_order=next_order)
        db.session.add(new_item)
        db.session.commit()
    return redirect(url_for('manage_lists'))

@app.route('/lists/<int:id>/items', methods=['POST'])
def add_list_item(id):
    content = request.form.get('content')
    if content:
        highest = ListItem.query.filter_by(list_id=id).order_by(ListItem.sort_order.desc()).first()
        next_order = (highest.sort_order + 1) if highest else 0

        new_item = ListItem(household_id=session['household_id'], list_id=id, content=content, sort_order=next_order)
        db.session.add(new_item)
        db.session.commit()
    return redirect(url_for('view_list', id=id))

@app.route('/lists/items/<int:item_id>/toggle', methods=['POST'])
def toggle_list_item(item_id):
    item = db.session.get(ListItem, item_id)
    if item:
        item.is_checked = not item.is_checked
        db.session.commit()
        return jsonify(success=True, is_checked=item.is_checked)
    return jsonify(success=False), 404

@app.route('/lists/items/<int:item_id>/delete', methods=['POST'])
def delete_list_item(item_id):
    item = db.session.get(ListItem, item_id)
    if item:
        item.is_deleted = True
        item.deleted_at = get_local_now()
        db.session.commit()
        return jsonify(success=True)
    return jsonify(success=False), 404

@app.route('/lists/<int:id>/reorder', methods=['POST'])
def reorder_list(id):
    order_data = request.json.get('order', [])
    for data in order_data:
        item = db.session.get(ListItem, int(data['id']))
        if item and item.list_id == id:
            item.sort_order = int(data['sort_order'])
    db.session.commit()
    return jsonify(success=True)

@app.route('/lists/unassigned/reorder', methods=['POST'])
def reorder_unassigned():
    order_data = request.json.get('order', [])
    hid = session.get('household_id')
    for data in order_data:
        item = db.session.get(ListItem, int(data['id']))
        if item and item.list_id is None and item.household_id == hid:
            item.sort_order = int(data['sort_order'])
    db.session.commit()
    return jsonify(success=True)

@app.route('/assets')
def assets():
    hid = session.get('household_id')
    all_assets = Asset.query.filter_by(household_id=hid, is_deleted=False).all()
    all_supplies = Supply.query.filter_by(household_id=hid).all()
    return render_template('assets.html', assets=all_assets, all_supplies=all_supplies)

@app.route('/assets/add', methods=['POST'])
def add_asset():
    new_asset = Asset(
        household_id=session['household_id'],
        name=request.form.get('name'),
        category=request.form.get('category'),
        context=format_context(request.form.get('context')),
        power_source=request.form.get('power_source'),
        battery_type=request.form.get('battery_type'),
        battery_lifespan_days=int(request.form.get('battery_lifespan_days')) if request.form.get('battery_lifespan_days') else None,
        brand=request.form.get('brand'),
        estimated_value=float(request.form.get('estimated_value')) if request.form.get('estimated_value') else None,
        condition=request.form.get('condition'),
        manual_url=request.form.get('manual_url'),
        purchase_url=request.form.get('purchase_url'),
        notes=request.form.get('notes')
    )
    # Handle file upload
    if 'image' in request.files:
        file = request.files['image']
        if file and file.filename != '':
            filename = secure_filename(file.filename)
            upload_path = os.path.join(app.config['UPLOAD_FOLDER'], 'assets')
            os.makedirs(upload_path, exist_ok=True)
            file.save(os.path.join(upload_path, filename))
            new_asset.image_filename = filename

    new_asset.is_for_sale = 'is_for_sale' in request.form
    supply_ids = request.form.getlist('supplies')
    new_asset.supplies = Supply.query.filter(Supply.id.in_(supply_ids)).all()

    db.session.add(new_asset)
    db.session.commit()
    log_activity(session.get('user_id'), 'add_asset', f"Added asset: {new_asset.name}")
    return redirect(url_for('assets'))

@app.route('/assets/<int:id>/edit', methods=['GET', 'POST'])
def edit_asset(id):
    asset = db.session.get(Asset, id)
    if not asset:
        flash("Asset not found.", "danger")
        return redirect(url_for('assets'))

    if request.method == 'POST':
        asset.name = request.form.get('name')
        asset.category = request.form.get('category')
        asset.context = format_context(request.form.get('context'))
        asset.notes = request.form.get('notes')
        asset.purchase_url = request.form.get('purchase_url')
        asset.brand = request.form.get('brand')
        asset.estimated_value = float(request.form.get('estimated_value')) if request.form.get('estimated_value') else None
        asset.condition = request.form.get('condition')
        asset.manual_url = request.form.get('manual_url')
        asset.power_source = request.form.get('power_source')
        asset.battery_type = request.form.get('battery_type')
        asset.battery_lifespan_days = int(request.form.get('battery_lifespan_days')) if request.form.get('battery_lifespan_days') else None

        if 'image' in request.files:
            file = request.files['image']
            if file and file.filename != '':
                filename = secure_filename(file.filename)
                upload_path = os.path.join(app.config['UPLOAD_FOLDER'], 'assets')
                os.makedirs(upload_path, exist_ok=True)
                file.save(os.path.join(upload_path, filename))
                asset.image_filename = filename

        asset.offer_price = float(request.form.get('offer_price')) if request.form.get('offer_price') else None
        asset.is_for_sale = 'is_for_sale' in request.form
        db.session.commit()
        flash(f"Asset '{asset.name}' updated successfully.", "success")
        return redirect(url_for('asset_detail', id=id))

    return render_template('asset_edit.html', asset=asset)

@app.route('/assets/<int:id>/delete', methods=['POST'])
def delete_asset(id):
    asset = db.session.get(Asset, id)
    if asset and asset.household_id == session.get('household_id'):
        asset.is_deleted = True
        asset.deleted_at = get_local_now()
        db.session.commit()
        flash(f"Asset '{asset.name}' deleted.", "success")
    return redirect(url_for('assets'))

@app.route('/assets/<int:id>')
def asset_detail(id):
    asset = db.session.get(Asset, id)
    hid = session.get('household_id')
    expenses = Expense.query.filter_by(asset_id=id).order_by(Expense.date.desc()).all()
    all_supplies = Supply.query.filter_by(household_id=hid).all()

    total_cost = sum(e.amount for e in expenses)
    maint_cost = sum(e.amount for e in expenses if e.is_maintenance)

    active_projects = asset.projects.filter_by(status='active').order_by(Project.created_at.desc()).all()
    completed_projects = asset.projects.filter_by(status='completed').order_by(Project.completed_at.desc()).all()

    return render_template('asset_detail.html', asset=asset, expenses=expenses,
                           total_cost=total_cost, maint_cost=maint_cost, all_supplies=all_supplies,
                           active_projects=active_projects, completed_projects=completed_projects)

@app.route('/assets/<int:id>/update_supplies', methods=['POST'])
def update_asset_supplies(id):
    asset = db.session.get(Asset, id)
    supply_ids = request.form.getlist('supplies')
    asset.supplies = Supply.query.filter(Supply.id.in_(supply_ids)).all()
    db.session.commit()
    flash(f"Updated linked supplies for {asset.name}.", "success")
    return redirect(url_for('asset_detail', id=id))

@app.route('/assets/<int:id>/toggle', methods=['POST'])
def asset_toggle_status(id):
    asset = db.session.get(Asset, id)
    if asset.status == 'available':
        asset.status = 'checked_out'
        asset.checked_out_by_id = session.get('user_id')
        asset.checked_out_at = get_local_now()
        log_activity(session.get('user_id'), 'checkout_asset', f"Checked out: {asset.name}")
    else:
        asset.status = 'available'
        asset.checked_out_by_id = None
        log_activity(session.get('user_id'), 'checkin_asset', f"Returned: {asset.name}")
    db.session.commit()
    return redirect(url_for('asset_detail', id=id))

@app.route('/assets/<int:asset_id>/add_schedule', methods=['POST'])
def add_maintenance_schedule(asset_id):
    sched = MaintenanceSchedule(
        asset_id=asset_id,
        name=request.form.get('name'),
        frequency_days=int(request.form.get('frequency_days')),
        next_due=get_local_now() + timedelta(days=int(request.form.get('frequency_days')))
    )
    db.session.add(sched)
    db.session.commit()
    return redirect(url_for('asset_detail', id=asset_id))

@app.route('/assets/<int:asset_id>/log_maintenance/<int:sched_id>', methods=['POST'])
def log_maintenance(asset_id, sched_id):
    sched = db.session.get(MaintenanceSchedule, sched_id)
    amount = float(request.form.get('amount'))
    desc = request.form.get('description') or f"Completed {sched.name}"

    db.session.add(Expense(asset_id=asset_id, amount=amount, description=desc, is_maintenance=True, maintenance_schedule_id=sched.id))

    sched.last_completed = get_local_now()
    sched.next_due = get_local_now() + timedelta(days=sched.frequency_days)

    db.session.commit()
    log_activity(session.get('user_id'), 'logged_maintenance', f"Performed {sched.name} on Asset #{asset_id}")
    return redirect(url_for('asset_detail', id=asset_id))

@app.route('/assets/<int:id>/expense', methods=['POST'])
def add_asset_expense(id):
    db.session.add(Expense(asset_id=id, amount=float(request.form.get('amount')), description=request.form.get('description'), is_maintenance=False))
    db.session.commit()
    return redirect(url_for('asset_detail', id=id))

@app.route('/supplies')
def supplies():
    hid = session.get('household_id')
    items = Supply.query.filter_by(household_id=hid, is_deleted=False).order_by(Supply.context, Supply.name).all()
    supplies_by_context = {}
    for item in items:
        supplies_by_context.setdefault(item.context or 'General', []).append(item)
    all_projects = Project.query.filter_by(household_id=hid, is_deleted=False).order_by(Project.name).all() if hid else []
    return render_template('supplies.html', supplies_by_context=supplies_by_context, all_projects=all_projects)

@app.route('/supplies/add', methods=['POST'])
def add_supply():
    auto_add = 'auto_add_to_shopping' in request.form
    add_now = 'add_to_list_now' in request.form

    new_supply = Supply(
        household_id=session['household_id'],
        name=request.form.get('name'),
        quantity=int(request.form.get('quantity') or 1),
        reorder_threshold=int(request.form.get('threshold') or 0),
        context=format_context(request.form.get('context')),
        purchase_url=request.form.get('purchase_url'),
        store_name=request.form.get('store_name'),
        auto_add_to_shopping=auto_add
    )
    db.session.add(new_supply)
    db.session.flush()

    if 'image' in request.files:
        file = request.files['image']
        if file and file.filename:
            filename = f"{uuid4().hex}_{secure_filename(file.filename)}"
            upload_path = os.path.join(app.config['UPLOAD_FOLDER'], 'supplies')
            os.makedirs(upload_path, exist_ok=True)
            file.save(os.path.join(upload_path, filename))
            new_supply.image_filename = filename

    project_ids = request.form.getlist('projects')
    if project_ids:
        new_supply.projects = Project.query.filter(Project.id.in_(project_ids)).all()

    if add_now:
        content = f"Buy: {new_supply.name}"
        if new_supply.store_name:
            content += f" ({new_supply.store_name})"

        highest = ListItem.query.filter_by(household_id=session['household_id'], list_id=None).order_by(ListItem.sort_order.desc()).first()
        next_order = (highest.sort_order + 1) if highest else 0

        db.session.add(ListItem(household_id=session['household_id'], list_id=None, content=content, sort_order=next_order))

    db.session.commit()
    log_activity(session.get('user_id'), 'add_supply', f"Added supply: {new_supply.name}")
    return redirect(url_for('supplies'))

@app.route('/supplies/<int:id>/edit', methods=['POST'])
def edit_supply(id):
    supply = db.session.get(Supply, id)
    if not supply or supply.household_id != session.get('household_id'):
        flash("Supply not found.", "danger")
        return redirect(url_for('supplies'))

    supply.name = request.form.get('name')
    supply.quantity = int(request.form.get('quantity') or 1)
    supply.reorder_threshold = int(request.form.get('threshold') or 0)
    supply.context = format_context(request.form.get('context'))
    supply.purchase_url = request.form.get('purchase_url')
    supply.store_name = request.form.get('store_name')
    supply.auto_add_to_shopping = 'auto_add_to_shopping' in request.form

    if 'image' in request.files:
        file = request.files['image']
        if file and file.filename:
            filename = f"{uuid4().hex}_{secure_filename(file.filename)}"
            upload_path = os.path.join(app.config['UPLOAD_FOLDER'], 'supplies')
            os.makedirs(upload_path, exist_ok=True)
            file.save(os.path.join(upload_path, filename))
            supply.image_filename = filename

    project_ids = request.form.getlist('projects')
    supply.projects = Project.query.filter(Project.id.in_(project_ids)).all() if project_ids else []

    db.session.commit()
    log_activity(session.get('user_id'), 'edit_supply', f"Updated supply: {supply.name}")
    flash(f"Supply '{supply.name}' updated.", "success")
    return redirect(url_for('supplies'))

@app.route('/supplies/<int:id>/delete', methods=['POST'])
def delete_supply(id):
    supply = db.session.get(Supply, id)
    if supply and supply.household_id == session.get('household_id'):
        supply.is_deleted = True
        supply.deleted_at = get_local_now()
        db.session.commit()
        flash(f"Supply '{supply.name}' deleted.", "success")
    return redirect(url_for('supplies'))

@app.route('/supplies/<int:id>/use', methods=['POST'])
def use_supply(id):
    supply = db.session.get(Supply, id)
    if supply.quantity > 0:
        supply.quantity -= 1
        if supply.quantity <= supply.reorder_threshold:
            if supply.auto_add_to_shopping:
                content = f"Restock: {supply.name}"
                if supply.store_name:
                    content += f" ({supply.store_name})"

                highest = ListItem.query.filter_by(household_id=session['household_id'], list_id=None).order_by(ListItem.sort_order.desc()).first()
                next_order = (highest.sort_order + 1) if highest else 0

                db.session.add(ListItem(household_id=session['household_id'], list_id=None, content=content, sort_order=next_order))
            else:
                db.session.add(ActionItem(household_id=session['household_id'], title=f"Buy: {supply.name}", item_type='errand'))
    db.session.commit()
    return redirect(url_for('supplies'))

@app.route('/users')
def manage_users():
    return render_template('users.html')

@app.route('/users/add', methods=['POST'])
def add_user():
    hid = session.get('household_id')
    font_preference = request.form.get('font_preference', 'default')
    if font_preference not in ('default', 'opendyslexic'):
        font_preference = 'default'
    new_user = User(
        household_id=hid,
        name=request.form.get('name'),
        weekday_capacity_points=int(request.form.get('weekday') or 20),
        weekend_capacity_points=int(request.form.get('weekend') or 30),
        role='member',
        font_preference=font_preference
    )
    db.session.add(new_user)
    db.session.commit()
    log_activity(session.get('user_id'), 'add_user', f"Added member: {new_user.name}")
    flash(f"Added new member: {new_user.name}", "success")
    return redirect(url_for('manage_users'))

@app.route('/users/<int:id>/edit', methods=['POST'])
def edit_user(id):
    u = db.session.get(User, id)
    if u:
        old_name = u.name
        u.name = request.form.get('name')
        u.weekday_capacity_points = int(request.form.get('weekday') or 20)
        u.weekend_capacity_points = int(request.form.get('weekend') or 30)
        font_preference = request.form.get('font_preference', u.font_preference or 'default')
        u.font_preference = font_preference if font_preference in ('default', 'opendyslexic') else 'default'
        db.session.commit()
        log_activity(session.get('user_id'), 'edit_user', f"Updated member details for: {old_name}")
        flash(f"Updated user: {u.name}", "success")
    return redirect(url_for('manage_users'))

@app.route('/expenses', methods=['GET', 'POST'])
def manage_expenses():
    hid = session.get('household_id')
    if request.method == 'POST': # This handles adding a new expense
        amount_str = request.form.get('amount')
        try:
            amount = float(amount_str)
        except (ValueError, TypeError):
            flash("Invalid amount entered.", "danger")
            return redirect(url_for('manage_expenses'))

        new_expense = Expense(
            project_id=int(request.form.get('project_id')) if request.form.get('project_id') else None,
            amount=amount,
            description=request.form.get('description'),
            notes=request.form.get('notes'),
            source=request.form.get('source'),
            url=request.form.get('url'),
            date=datetime.strptime(request.form.get('date'), '%Y-%m-%d') if request.form.get('date') else get_local_now()
        )
        db.session.add(new_expense)
        db.session.commit()
        flash("Expense record added.", "success")
        return redirect(url_for('manage_expenses'))

    page = request.args.get('page', 1, type=int)
    expenses_query = Expense.query.join(Project).filter(Project.household_id == hid, Expense.is_deleted==False).order_by(Expense.date.desc())
    expenses = expenses_query.paginate(page=page, per_page=PER_PAGE, error_out=False)
    return render_template('expenses.html', expenses=expenses)

@app.route('/expenses/<int:id>/delete', methods=['POST'])
def delete_expense(id):
    expense = db.session.get(Expense, id)
    # This check is a bit indirect, needs improvement if expenses can exist without projects
    if expense and expense.project and expense.project.household_id == session.get('household_id'):
        expense.is_deleted = True
        expense.deleted_at = get_local_now()
        db.session.commit()
        flash("Expense record deleted.", "success")
    return redirect(url_for('manage_expenses'))

@app.route('/reports/contexts')
def context_report():
    hid = session.get('household_id')
    active_tasks = ActionItem.query.filter(
        ActionItem.household_id == hid,
        ActionItem.is_deleted == False,
        ActionItem.status.notin_(['done', 'archived']),
        ActionItem.context.isnot(None)
    ).order_by(ActionItem.context.asc(), ActionItem.title.asc()).all()

    context_counts = {}
    context_tasks = {}
    for task in active_tasks:
        context = task.context
        context_counts[context] = context_counts.get(context, 0) + 1
        context_tasks.setdefault(context, []).append(task)

    context_breakdown = sorted(context_tasks.items(), key=lambda item: (-len(item[1]), item[0]))
    context_labels = [context for context, _ in context_breakdown]
    context_data = [len(tasks) for _, tasks in context_breakdown]

    return render_template(
        'context_report.html',
        context_labels=context_labels,
        context_data=context_data,
        context_breakdown=context_breakdown
    )


@app.route('/reports/expenses')
def expense_report():
    hid = session.get('household_id')
    start_date_str = request.args.get('start_date')
    end_date_str = request.args.get('end_date')

    # --- Chart Data ---
    monthly_expenses = db.session.query(
        db.func.strftime('%Y-%m', Expense.date).label('month'),
        db.func.sum(Expense.amount).label('total_amount')
    ).outerjoin(Project, Project.id == Expense.project_id)\
     .filter(Project.household_id == hid, Expense.is_deleted == False)\
     .group_by(db.func.strftime('%Y-%m', Expense.date)).order_by(db.func.strftime('%Y-%m', Expense.date)).all()
    labels = [row.month for row in monthly_expenses]
    data = [row.total_amount for row in monthly_expenses]

    # --- Recent Expenses List ---
    recent_expenses_query = Expense.query.join(Project).filter(Project.household_id == hid, Expense.is_deleted == False)

    if start_date_str:
        start_date = datetime.strptime(start_date_str, '%Y-%m-%d')
        recent_expenses_query = recent_expenses_query.filter(Expense.date >= start_date)
    if end_date_str:
        end_date = datetime.strptime(end_date_str, '%Y-%m-%d')
        recent_expenses_query = recent_expenses_query.filter(Expense.date <= end_date)

    recent_expenses = recent_expenses_query.order_by(Expense.date.desc()).limit(20).all()

    return render_template(
        'expense_report.html',
        labels=labels,
        data=data,
        expenses=recent_expenses,
        start_date=start_date_str,
        end_date=end_date_str
    )


@app.route('/expenses/<int:id>/edit', methods=['POST'])
def edit_expense(id):
    expense = db.session.get(Expense, id)
    # Add household check for security
    if expense and expense.project.household_id == session.get('household_id'):
        expense.description = request.form.get('description')
        expense.notes = request.form.get('notes')
        expense.amount = float(request.form.get('amount'))
        expense.source = request.form.get('source')
        expense.url = request.form.get('url')
        expense.project_id = int(request.form.get('project_id')) if request.form.get('project_id') else None
        expense.date = datetime.strptime(request.form.get('date'), '%Y-%m-%d') if request.form.get('date') else expense.date
        db.session.commit()
        flash("Expense updated.", "success")
    return redirect(url_for('manage_expenses'))

@app.route('/today_done')
def today_done_view():
    hid = session.get('household_id')
    today = get_local_now().date()
    period_options = {
        '1d': {'label': '1 Day', 'days': 1},
        '7d': {'label': '7 Days', 'days': 7},
        '4w': {'label': '4 Weeks', 'days': 28},
        '1y': {'label': '1 Year', 'days': 365},
    }
    period = request.args.get('period', '1d')
    if period not in period_options:
        period = '1d'
    try:
        selected_date = datetime.strptime(request.args.get('date', today.isoformat()), '%Y-%m-%d').date()
    except ValueError:
        selected_date = today
    selected_date = min(selected_date, today)
    period_days = period_options[period]['days']
    start_date = selected_date - timedelta(days=period_days - 1)
    period_start = datetime(start_date.year, start_date.month, start_date.day)
    period_end = datetime(selected_date.year, selected_date.month, selected_date.day) + timedelta(days=1)

    tasks = ActionItem.query.filter(
        ActionItem.household_id == hid,
        ActionItem.is_deleted == False,
        ActionItem.status.in_(['done', 'archived']),
        ActionItem.completed_at >= period_start,
        ActionItem.completed_at < period_end
    ).order_by(ActionItem.completed_at.desc()).all()

    total_tasks = len(tasks)
    total_points = sum(task.complexity_fib or 0 for task in tasks)
    total_time = sum(task.time_estimate or 0 for task in tasks)
    previous_date = selected_date - timedelta(days=period_days)
    next_date = selected_date + timedelta(days=period_days)

    return render_template(
        'today_done.html',
        tasks=tasks,
        total_tasks=total_tasks,
        total_points=total_points,
        total_time=total_time,
        period=period,
        period_options=period_options,
        start_date=start_date,
        selected_date=selected_date,
        previous_date=previous_date,
        next_date=next_date,
        can_go_next=next_date <= today
    )

@app.route('/archive')
def archive_view():
    hid = session.get('household_id')
    page = request.args.get('page', 1, type=int)
    q = request.args.get('q', '').strip()

    # Query for completed ActionItems
    action_query = ActionItem.query.filter_by(household_id=hid, status='archived')
    if q:
        # Join with Project to search project name, using isouter=True to include actions without projects
        action_query = action_query.join(Project, ActionItem.project_id == Project.id, isouter=True).filter(
            (ActionItem.title.ilike(f'%{q}%')) |
            (ActionItem.description.ilike(f'%{q}%')) |
            (Project.name.ilike(f'%{q}%'))
        )
    archived_actions = action_query.order_by(ActionItem.completed_at.desc()).paginate(page=page, per_page=PER_PAGE, error_out=False)

    # Query for completed Projects
    project_query = Project.query.filter_by(household_id=hid, status='completed')
    if q:
        project_query = project_query.filter(
            (Project.name.ilike(f'%{q}%')) |
            (Project.description.ilike(f'%{q}%'))
        )
    completed_projects = project_query.order_by(Project.completed_at.desc()).paginate(page=page, per_page=PER_PAGE, error_out=False)

    return render_template('archive.html',
                           archived_actions=archived_actions,
                           completed_projects=completed_projects,
                           q=q,
                           current_page=page,
                           per_page=PER_PAGE,
                           action_endpoint='archive_view', # For pagination links
                           project_endpoint='archive_view' # For pagination links
                           )

@app.route('/search')
def search():
    hid = session.get('household_id')
    q = request.args.get('q', '').strip()
    tasks = []
    projects = []

    if hid and q:
        search_term = f'%{q}%'
        tasks = ActionItem.query.join(Project, ActionItem.project_id == Project.id, isouter=True).filter(
            ActionItem.household_id == hid,
            ActionItem.is_deleted == False,
            (ActionItem.title.ilike(search_term)) |
            (ActionItem.description.ilike(search_term)) |
            (Project.name.ilike(search_term))
        ).order_by(ActionItem.status, ActionItem.created_at.desc()).all()
        projects = Project.query.filter(
            Project.household_id == hid,
            Project.is_deleted == False,
            (Project.name.ilike(search_term)) |
            (Project.description.ilike(search_term)) |
            (Project.notes.ilike(search_term))
        ).order_by(Project.status, Project.created_at.desc()).all()

    return render_template(
        'search.html',
        q=q,
        tasks=tasks,
        projects=projects,
        task_count=len(tasks),
        project_count=len(projects)
    )

@app.route('/admin/run_archive_job', methods=['POST'])
def run_archive_job(): # Manually trigger the archive job
    archive_done_tasks_job()
    flash("Manually triggered archive job.", "info")
    return redirect(url_for('dashboard'))

@app.route('/switch_user', methods=['POST'])
def switch_user():
    user = db.session.get(User, request.form.get('user_id'))
    if user:
        session['user_id'] = user.id
        session['household_id'] = user.household_id
    return redirect(request.referrer or url_for('kanban'))

@app.route('/help')
def help_view():
    return render_template('help.html')

def get_default_project_phase(project_id):
    if not project_id:
        return None
    project = db.session.get(Project, project_id)
    if not project:
        return None

    phase = ProjectPhase.query.filter_by(project_id=project.id, is_deleted=False).order_by(ProjectPhase.sort_order.asc(), ProjectPhase.created_at.asc()).first()
    if not phase:
        phase = ProjectPhase(project_id=project.id, household_id=project.household_id, name='General', sort_order=0)
        db.session.add(phase)
        db.session.flush()
    return phase


def get_export_data():
    """Helper function to get all database data as a serializable dictionary."""
    data = {}
    for table in db.metadata.sorted_tables:
        rows = db.session.execute(table.select()).mappings().all()
        table_data = []
        for row in rows:
            row_dict = dict(row)
            for k, v in row_dict.items():
                if isinstance(v, (datetime, date)):
                    row_dict[k] = v.isoformat()
            table_data.append(row_dict)
        data[table.name] = table_data
    return data

with app.app_context():
    setup_db()

if __name__ == '__main__':
    scheduler.init_app(app)
    # Add the new daily backup job to the scheduler
    scheduler.add_job(id='DailyBackupJob', func=daily_backup_job, trigger='cron', hour=2) # Runs at 2 AM
    scheduler.add_job(id='PushDueRemindersJob', func=push_due_reminders_job, trigger='cron', minute='*') # Checked every minute; actual send time is configurable in Settings
    scheduler.start()
    app.run(host='0.0.0.0', port=5000, debug=True)