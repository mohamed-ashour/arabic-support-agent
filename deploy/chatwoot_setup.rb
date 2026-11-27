# Idempotent Chatwoot configuration for.
#
#   docker compose … exec -T rails bundle exec rails runner - < deploy/chatwoot_setup.rb
#
# Prints one line starting with SETUP_JSON: carrying ids and credentials. The host script writes
# the credentials straight into /etc/support/secrets; nobody should read that line.

require 'json'
require 'securerandom'

raise 'expected exactly one Chatwoot account' unless Account.count == 1

account = Account.first
account.update!(locale: 'ar') unless account.locale == 'ar'
account.enable_features!('ip_lookup') unless account.feature_enabled?('ip_lookup')

team = account.teams.find_or_create_by!(name: 'خدمة العملاء') do |t|
  t.description = 'Human CS queue: every bot handoff and every draft lands here.'
  t.allow_auto_assign = true
end

# The tracer page and the staging website. Production (example.com) is added at
# the draft-mode go-live, together with its SUPPORT_CHAT_ENABLED flag.
WIDGET_DOMAINS = 'support.example.com,staging.example.com'

inbox = account.inboxes.find_by(name: 'موقع الأكاديمية')
unless inbox
  channel = Channel::WebWidget.create!(
    account: account,
    website_url: 'https://example.com',
    widget_color: '#3361ff',
    welcome_title: 'أهلاً بك في أكاديمية المثال',
    welcome_tagline: 'اسألنا عن الدورات والأسعار أو عن حسابك، ونرد عليك هنا.',
    hmac_mandatory: true,
    pre_chat_form_enabled: false,
    continuity_via_email: false,
    allowed_domains: WIDGET_DOMAINS
  )
  inbox = account.inboxes.create!(name: 'موقع الأكاديمية', channel: channel, greeting_enabled: false,
                                  enable_auto_assignment: true)
end
inbox.channel.update!(hmac_mandatory: true) unless inbox.channel.hmac_mandatory
inbox.channel.update!(allowed_domains: WIDGET_DOMAINS) unless inbox.channel.allowed_domains == WIDGET_DOMAINS
# No email-collection prompts: they post template messages into every new conversation.
inbox.update!(enable_email_collect: false) if inbox.enable_email_collect

bot = AgentBot.find_or_create_by!(account: account, name: 'مساعد الأكاديمية') do |b|
  b.description = 'Example Academy AI support agent (draft mode).'
  b.outgoing_url = 'http://agent:8080/chatwoot/webhook'
end
bot.update!(outgoing_url: 'http://agent:8080/chatwoot/webhook') if bot.outgoing_url != 'http://agent:8080/chatwoot/webhook'
bot.update!(secret: SecureRandom.hex(32)) if bot.secret.blank?
link = AgentBotInbox.find_or_create_by!(inbox: inbox) { |l| l.agent_bot = bot }
link.update!(agent_bot: bot, status: :active) unless link.agent_bot_id == bot.id && link.active?

reader = User.find_by(email: 'agent-reader@support.example.com')
unless reader
  reader = User.new(name: 'Agent thread reader', email: 'agent-reader@support.example.com',
                    password: "#{SecureRandom.base64(36)}aA1!")
  reader.skip_confirmation!
  reader.save!
end
AccountUser.find_or_create_by!(account: account, user: reader) { |au| au.role = :agent }
InboxMember.find_or_create_by!(inbox: inbox, user: reader)

%w[product-defect bot-handoff verified staff-session].each { |title| account.labels.find_or_create_by!(title: title) }

puts 'SETUP_JSON:' + {
  account_id: account.id, team_id: team.id, inbox_id: inbox.id, bot_id: bot.id, reader_id: reader.id,
  website_token: inbox.channel.website_token,
  hmac_token: inbox.channel.hmac_token,
  bot_token: bot.access_token.token,
  bot_secret: bot.secret,
  reader_token: reader.access_token.token
}.to_json
