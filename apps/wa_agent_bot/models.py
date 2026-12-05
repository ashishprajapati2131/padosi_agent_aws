"""
WhatsApp Agent Bot — Database Models

Tracks conversation state for each WhatsApp phone number through the
registration flow and post-login command handling.
"""

from django.core.exceptions import ObjectDoesNotExist
from django.db import models
from django.utils import timezone


class WaBotSession(models.Model):
    """
    Tracks the state of each WhatsApp conversation for agent registration
    and post-login command handling. One session per unique phone number.
    """

    # ── State constants ─────────────────────────────────────────────────
    STATE_WELCOME = 'welcome'
    STATE_ASK_FULLNAME = 'ask_fullname'
    STATE_ASK_EMAIL = 'ask_email'
    STATE_ASK_MOBILE = 'ask_mobile'
    STATE_ASK_STATE = 'ask_state'
    STATE_ASK_PINCODE = 'ask_pincode'
    STATE_ASK_EXPERIENCE = 'ask_experience'
    STATE_ASK_SEGMENTS = 'ask_segments'
    STATE_CONFIRM_DETAILS = 'confirm_details'
    STATE_ASK_PLAN = 'ask_plan'
    STATE_AWAITING_PAYMENT = 'awaiting_payment'
    STATE_CREATING_ACCOUNT = 'creating_account'
    STATE_REGISTRATION_DONE = 'registration_done'
    STATE_LOGGED_IN = 'logged_in'
    STATE_LIAFI = 'liafi'  # LIAFI event flow; sub-step in session_context['liafi_step']

    STATE_CHOICES = [
        (STATE_WELCOME, 'Welcome'),
        (STATE_ASK_FULLNAME, 'Ask Full Name'),
        (STATE_ASK_EMAIL, 'Ask Email'),
        (STATE_ASK_MOBILE, 'Ask Mobile'),
        (STATE_ASK_STATE, 'Ask State'),
        (STATE_ASK_PINCODE, 'Ask Pincode'),
        (STATE_ASK_EXPERIENCE, 'Ask Experience'),
        (STATE_ASK_SEGMENTS, 'Ask Segments'),
        (STATE_CONFIRM_DETAILS, 'Confirm Details'),
        (STATE_ASK_PLAN, 'Ask Plan Selection'),
        (STATE_AWAITING_PAYMENT, 'Awaiting Payment'),
        (STATE_CREATING_ACCOUNT, 'Creating Account'),
        (STATE_REGISTRATION_DONE, 'Registration Done'),
        (STATE_LOGGED_IN, 'Logged In'),
        (STATE_LIAFI, 'LIAFI Event Flow'),
    ]

    # ── Fields ──────────────────────────────────────────────────────────
    phone_number = models.CharField(
        max_length=20,
        unique=True,
        db_index=True,
        help_text='WhatsApp number in international format, e.g. 919876543210',
    )
    state = models.CharField(
        max_length=50,
        choices=STATE_CHOICES,
        default=STATE_WELCOME,
        db_index=True,
    )
    registration_data = models.JSONField(
        default=dict,
        blank=True,
        help_text='Accumulated registration form data collected during the conversation',
    )
    agent = models.ForeignKey(
        'agents.Agent',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='wa_bot_sessions',
        help_text='Linked agent record after successful registration',
        db_constraint=False,
    )
    is_registered = models.BooleanField(
        default=False,
        help_text='True once the agent account has been created',
    )
    is_logged_in = models.BooleanField(
        default=False,
        help_text='True once the agent has received credentials and is in post-login mode',
    )
    generated_password = models.CharField(
        max_length=128,
        blank=True,
        default='',
        help_text='Temporary generated password (sent once, should be changed on first login)',
    )
    session_context = models.JSONField(
        default=dict,
        blank=True,
        help_text='Temporary context data for multi-step operations',
    )
    message_count = models.PositiveIntegerField(
        default=0,
        help_text='Total messages received in this session',
    )
    last_message_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='Timestamp of the last incoming message',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'wa_bot_sessions'
        ordering = ['-updated_at']
        verbose_name = 'WhatsApp Bot Session'
        verbose_name_plural = 'WhatsApp Bot Sessions'

    def __str__(self):
        return f"WaBotSession({self.phone_number}, state={self.state})"

    def update_last_activity(self):
        """Bump the message count and last-activity timestamp."""
        self.message_count += 1
        self.last_message_at = timezone.now()

    def drop_missing_agent(self):
        """Forget a linked agent that no longer exists. Agents are also deleted outside Django (admin
        services, the mobile API, SQL), which leaves agent_id behind, and reading self.agent then raises
        Agent.DoesNotExist mid-chat. The chat carries on as if never linked."""
        if not self.agent_id:
            return
        try:
            self.agent
        except ObjectDoesNotExist:
            self.agent = None
            self.is_registered = False
            self.is_logged_in = False
            self.save(update_fields=["agent", "is_registered", "is_logged_in"])


class WaBotMessageLog(models.Model):
    """
    Audit log of all messages sent and received through the bot.
    Useful for debugging and analytics.
    """

    DIRECTION_IN = 'in'
    DIRECTION_OUT = 'out'
    DIRECTION_CHOICES = [
        (DIRECTION_IN, 'Incoming'),
        (DIRECTION_OUT, 'Outgoing'),
    ]

    STATUS_SENT = 'sent'
    STATUS_FAILED = 'failed'
    STATUS_RECEIVED = 'received'
    STATUS_CHOICES = [
        (STATUS_SENT, 'Sent'),
        (STATUS_FAILED, 'Failed'),
        (STATUS_RECEIVED, 'Received'),
    ]

    # What triggered the message, so admins can filter e.g. only lead alerts.
    CATEGORY_CHOICES = [
        ('bot', 'Bot conversation'),
        ('lead_alert', 'Lead alert'),
        ('card_view_alert', 'Card view alert'),
        ('profile_view_alert', 'Profile view alert'),
        ('approval', 'Approval notice'),
        ('rejection', 'Rejection notice'),
        ('welcome', 'Welcome / credentials'),
        ('admin_test', 'Admin test message'),
        ('rate_limit', 'Rate-limit warning'),
        ('simulator', 'Simulator'),
        ('broadcast', 'Broadcast'),
        ('liafi_reminder', 'LIAFI reminder'),
    ]

    # Null for messages sent to numbers that never chatted with the bot (e.g. lead alerts).
    session = models.ForeignKey(
        WaBotSession,
        on_delete=models.CASCADE,
        related_name='message_logs',
        db_constraint=False,
        null=True,
        blank=True,
    )
    phone_number = models.CharField(max_length=20, blank=True, default='', db_index=True)
    direction = models.CharField(max_length=3, choices=DIRECTION_CHOICES)
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default='bot', db_index=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_SENT, db_index=True)
    error = models.CharField(max_length=500, blank=True, default='')
    content = models.TextField(help_text='Message text content')
    state_at_time = models.CharField(
        max_length=50,
        blank=True,
        default='',
        help_text='Bot state when this message was processed',
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = 'wa_bot_message_logs'
        ordering = ['created_at']
        # Broadcast dedup (already_sent) filters on these together (audit WA13).
        indexes = [
            models.Index(fields=['phone_number', 'category', 'created_at'], name='wa_msglog_phone_cat_idx'),
        ]
        verbose_name = 'WhatsApp Bot Message Log'
        verbose_name_plural = 'WhatsApp Bot Message Logs'

    def __str__(self):
        return f"[{self.direction}/{self.status}] {self.phone_number} @ {self.created_at}"


class WaBroadcast(models.Model):
    """One admin broadcast, sent slowly by the 'wa-broadcast' background job (apps/wa_agent_bot/services/broadcast.py)."""

    STATUS_RUNNING = "running"
    STATUS_BLOCKED = "blocked"  # WhatsApp disconnected/banned or sends keep failing; re-checked automatically
    STATUS_DONE = "done"
    STATUS_CANCELLED = "cancelled"
    STATUS_CHOICES = [
        (STATUS_RUNNING, "Running"),
        (STATUS_BLOCKED, "Paused - WhatsApp blocked/disconnected"),
        (STATUS_DONE, "Finished"),
        (STATUS_CANCELLED, "Stopped"),
    ]

    message = models.TextField()
    add_link = models.BooleanField(default=True)
    send_card = models.BooleanField(default=True, help_text="Send the agent's profile card as a photo with the text as caption")
    rate_count = models.PositiveIntegerField(default=49, help_text="Messages per rate_hours")
    rate_hours = models.FloatField(default=4)
    min_gap_seconds = models.PositiveIntegerField(default=60, help_text="Minimum delay between two messages")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_RUNNING, db_index=True)
    next_send_at = models.DateTimeField(null=True, blank=True)
    blocked_at = models.DateTimeField(null=True, blank=True)
    next_check_at = models.DateTimeField(null=True, blank=True)
    fail_streak = models.PositiveIntegerField(default=0)
    alert_sent = models.BooleanField(default=False)
    alert_email = models.EmailField(blank=True, default="")
    last_error = models.CharField(max_length=500, blank=True, default="")
    created_by = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "wa_broadcasts"
        ordering = ["-id"]

    def __str__(self):
        return f"Broadcast #{self.pk} ({self.status})"

    @property
    def gap_seconds(self):
        """Seconds between two messages: the per-message delay or the hourly rate, whichever is slower."""
        per_rate = (self.rate_hours * 3600 / self.rate_count) if self.rate_count else 0
        return max(self.min_gap_seconds, per_rate)


class WaBroadcastRecipient(models.Model):
    STATUS_PENDING = "pending"
    STATUS_SENT = "sent"
    STATUS_FAILED = "failed"
    STATUS_SKIPPED = "skipped"  # already got this exact text
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_SENT, "Sent"),
        (STATUS_FAILED, "Failed"),
        (STATUS_SKIPPED, "Skipped"),
    ]

    broadcast = models.ForeignKey(WaBroadcast, on_delete=models.CASCADE, related_name="recipients")
    phone = models.CharField(max_length=15)
    name = models.CharField(max_length=255, blank=True, default="")
    link = models.CharField(max_length=500, blank=True, default="")
    image_url = models.CharField(max_length=500, blank=True, default="")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING)
    error = models.CharField(max_length=500, blank=True, default="")
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "wa_broadcast_recipients"
        ordering = ["id"]
        constraints = [models.UniqueConstraint(fields=["broadcast", "phone"], name="uniq_wa_broadcast_phone")]
        indexes = [models.Index(fields=["broadcast", "status"], name="wa_bcast_status_idx")]


class MdrtJourney(models.Model):
    """One visitor's run through the public Mission MDRT 2027 planner (/LIC/MissionMDRT2027).

    Saved from the first tap; every later answer and screen updates it, so drop-offs are kept too.
    Admin: WhatsApp → LIAFI flow → MDRT 2027.
    """

    # Screens in order; `furthest_step` only moves forward, `last_step` is where they were last seen.
    STEPS = [
        ("landing", "Opened page"),
        ("q1", "Q1 current club"),
        ("q2", "Q2 target club"),
        ("q3", "Q3 average FYP"),
        ("q4", "Q4 what's missing"),
        ("report", "Saw report"),
        ("plans", "Saw plans"),
        ("details", "Details form"),
        ("done", "Submitted"),
    ]
    STEP_KEYS = [k for k, _ in STEPS]

    STATUS_CHOICES = [
        ("new", "New"),
        ("contacted", "Contacted"),
        ("interested", "Interested"),
        ("visited", "Visited stall"),
        ("converted", "Converted"),
        ("lost", "Not interested"),
    ]

    token = models.CharField(max_length=40, unique=True)
    wa_session = models.ForeignKey(WaBotSession, null=True, blank=True, on_delete=models.SET_NULL, related_name="mdrt_journeys")
    source = models.CharField(max_length=40, blank=True, default="", help_text="whatsapp, utm_source or direct")
    name = models.CharField(max_length=120, blank=True, default="")
    mobile = models.CharField(max_length=15, blank=True, default="", db_index=True)
    email = models.CharField(max_length=190, blank=True, default="")
    branch_code = models.CharField(max_length=30, blank=True, default="")
    language = models.CharField(max_length=10, blank=True, default="", help_text="Report language the visitor chose (code)")
    current_club = models.CharField(max_length=60, blank=True, default="")
    target_club = models.CharField(max_length=60, blank=True, default="")
    intl_target = models.CharField(max_length=10, blank=True, default="")
    avg_fyp = models.PositiveIntegerField(default=0)
    missing = models.JSONField(default=list, blank=True)
    customers_needed = models.PositiveIntegerField(default=0)
    recommended_plan = models.CharField(max_length=40, blank=True, default="")
    chosen_plan = models.CharField(max_length=40, blank=True, default="")
    plan_price = models.PositiveIntegerField(default=0, help_text="Plan price before GST when it was chosen")
    furthest_step = models.CharField(max_length=12, default="landing", db_index=True)
    last_step = models.CharField(max_length=12, default="landing")
    event_count = models.PositiveIntegerField(default=0)
    submitted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default="new", db_index=True)
    admin_note = models.TextField(blank=True, default="")
    ip = models.CharField(max_length=45, blank=True, default="")
    user_agent = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)  # list ordering, retention job

    class Meta:
        db_table = "mdrt2027_journeys"
        ordering = ["-updated_at"]

    def __str__(self):
        return f"MDRT journey #{self.pk} ({self.furthest_step})"

    @property
    def step_label(self):
        return dict(self.STEPS).get(self.furthest_step, self.furthest_step)


class MdrtEvent(models.Model):
    """Every tap / screen of an MdrtJourney, in order (the full recording)."""

    journey = models.ForeignKey(MdrtJourney, on_delete=models.CASCADE, related_name="events")
    step = models.CharField(max_length=12)
    action = models.CharField(max_length=40)
    data = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "mdrt2027_events"
        ordering = ["id"]
        indexes = [models.Index(fields=["journey", "id"], name="mdrt_event_journey_idx")]


class MdrtReportTranslation(models.Model):
    """The 70-page report's text in one language: {english template: translation}.

    Kept out of SiteSetting: that table is cached and loaded whole on every page, and
    23 languages of report text would make every request carry megabytes.
    """

    lang = models.CharField(max_length=10, unique=True)
    data = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "mdrt2027_report_i18n"

    def __str__(self):
        return f"MDRT report text ({self.lang})"


class LicBranch(models.Model):
    """LIC branch office, uploaded in Admin → WhatsApp → LIC branches. The LIAFI flow looks up the
    branch code an agent enters and shows these details in the profile-reserved message."""

    code = models.CharField(max_length=20, unique=True, help_text="Without spaces, upper case (e.g. 18A)")
    name = models.CharField(max_length=150)
    division = models.CharField(max_length=100, blank=True, default="")
    zone = models.CharField(max_length=100, blank=True, default="")
    incharge = models.CharField(max_length=150, blank=True, default="")
    phone = models.CharField(max_length=100, blank=True, default="")
    email = models.CharField(max_length=150, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "lic_branches"
        ordering = ["code"]

    def __str__(self):
        return f"{self.name} ({self.code})"


class BotFlow(models.Model):
    """An admin-built WhatsApp flow (Admin → WhatsApp → Bot Flows), started by its own keywords.
    Separate from the coded flows (registration, LIAFI), which it never changes."""

    name = models.CharField(max_length=120)
    keywords = models.CharField(max_length=300, help_text="Comma separated; the whole message must match one")
    is_active = models.BooleanField(default=False)
    start_step = models.CharField(max_length=40, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "wa_bot_flows"
        ordering = ["name"]

    def __str__(self):
        return self.name

    def keyword_list(self):
        return [k.strip().lower() for k in self.keywords.split(",") if k.strip()]


class BotFlowStep(models.Model):
    MESSAGE, QUESTION, CONDITION = "message", "question", "condition"
    KINDS = [(MESSAGE, "Message (text, picture, buttons)"), (QUESTION, "Question (save the answer)"),
             (CONDITION, "Condition (if … go to …)")]

    flow = models.ForeignKey(BotFlow, on_delete=models.CASCADE, related_name="steps")
    key = models.CharField(max_length=40, help_text="Short name other steps point to, e.g. welcome")
    kind = models.CharField(max_length=20, choices=KINDS, default=MESSAGE)
    position = models.PositiveIntegerField(default=0)
    text = models.TextField(blank=True, default="")
    translations = models.JSONField(default=dict, blank=True, help_text="{language code: text}")
    image_url = models.CharField(max_length=500, blank=True, default="")
    options = models.JSONField(default=list, blank=True, help_text="[{label, next, link}]")
    save_as = models.CharField(max_length=40, blank=True, default="")
    validation = models.CharField(max_length=20, blank=True, default="text")
    next_step = models.CharField(max_length=40, blank=True, default="")
    condition = models.JSONField(default=dict, blank=True, help_text="{var, op, value, then, else}")

    class Meta:
        db_table = "wa_bot_flow_steps"
        ordering = ["position", "id"]
        unique_together = [("flow", "key")]

    def __str__(self):
        return f"{self.flow_id}:{self.key}"


class BotFlowResponse(models.Model):
    """What one person answered in a flow (one row per phone and flow, updated as they go)."""

    flow = models.ForeignKey(BotFlow, on_delete=models.CASCADE, related_name="responses")
    phone_number = models.CharField(max_length=20, db_index=True)
    answers = models.JSONField(default=dict, blank=True)
    completed = models.BooleanField(default=False)
    started_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "wa_bot_flow_responses"
        ordering = ["-updated_at"]
        unique_together = [("flow", "phone_number")]
