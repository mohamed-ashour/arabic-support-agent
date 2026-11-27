# Fed to `bundle exec rails runner -` on the isolated/production Chatwoot Rails
# container by conversations.py. Only IDs, timestamps and storage keys leave Rails.
require 'json'
require 'base64'
require 'googleauth'
require 'net/http'
require 'uri'
require 'securerandom'
require 'time'

BACKUP_BUCKET = 'chatwoot-backups'
MEDIA_BUCKET = 'chatwoot-media'

def http_json(method, url, token: nil, data: nil, headers: {})
  uri = URI(url)
  request = Net::HTTP.const_get(method.capitalize).new(uri)
  request['Authorization'] = "Bearer #{token}" if token
  headers.each { |name, value| request[name] = value }
  request.body = data if data
  response = Net::HTTP.start(uri.host, uri.port, use_ssl: uri.scheme == 'https', open_timeout: 3, read_timeout: 10) do |http|
    http.request(request)
  end
  raise "#{method} #{uri.host} returned HTTP #{response.code}" unless response.is_a?(Net::HTTPSuccess)

  JSON.parse(response.body)
end

def service_token(path, scope)
  File.open(path) do |key|
    Google::Auth::ServiceAccountCredentials.make_creds(json_key_io: key, scope: scope)
                                           .fetch_access_token!.fetch('access_token')
  end
end

def media_token
  service_token('/run/secrets/chatwoot_gcs', 'https://www.googleapis.com/auth/devstorage.read_only')
end

def writer_token
  service_token('/run/secrets/walg_gcs', 'https://www.googleapis.com/auth/devstorage.read_write')
end

def object_generations(key, token)
  base = "https://storage.googleapis.com/storage/v1/b/#{MEDIA_BUCKET}/o"
  [key, "variants/#{key}/"].flat_map do |prefix|
    %w[versions softDeleted].flat_map do |flag|
      page = nil
      items = []
      loop do
        query = { prefix: prefix, flag => 'true' }
        query[:pageToken] = page if page
        response = http_json('get', "#{base}?#{URI.encode_www_form(query)}", token: token)
        items.concat(response.fetch('items', []).select { |item| prefix.end_with?('/') || item['name'] == key }.map do |item|
          { 'name' => item.fetch('name'), 'generation' => item.fetch('generation'), 'state' => flag,
            'hard_delete_time' => item['hardDeleteTime'] }
        end)
        page = response['nextPageToken']
        break unless page
      end
      items
    end
  end
end

def prepared_blobs(plan)
  read_token = media_token if plan.fetch('blobs').any? { |blob| blob['service'] == 'google' }
  plan.fetch('blobs').map do |blob|
    blob.merge('generations' => blob['service'] == 'google' ? object_generations(blob.fetch('key'), read_token) : [])
  end
end

def record_exclusion(plan, reason, actor, blobs, token)
  manifest = plan.merge(
    'reason' => reason, 'actor' => actor, 'recorded_at' => Time.now.utc.iso8601,
    'blobs' => blobs
  )
  name = "exclusions/#{Time.now.utc.strftime('%Y%m%dT%H%M%SZ')}-#{SecureRandom.uuid}.json"
  generation = upload_manifest(name, manifest, token: token)
  [manifest, name, generation]
end

def upload_manifest(name, manifest, token: nil)
  query = URI.encode_www_form(uploadType: 'media', name: name, ifGenerationMatch: 0)
  result = http_json('post', "https://storage.googleapis.com/upload/storage/v1/b/#{BACKUP_BUCKET}/o?#{query}",
                     token: token || writer_token, data: JSON.generate(manifest),
                     headers: { 'Content-Type' => 'application/json' })
  raise 'GCS did not confirm the immutable manifest' unless result['name'] == name && result['generation']

  result['generation']
end

def emit(value)
  puts "SUPPORT_RETENTION_JSON=#{JSON.generate(value)}"
end

def plan_for(id)
  conversation = Conversation.find_by(id: id)
  return nil unless conversation

  messages = Message.unscoped.where(conversation_id: id).order(:id)
  message_ids = messages.pluck(:id)
  attachments = Attachment.where(message_id: message_ids).order(:id)
  external_attachment_ids = attachments.filter_map do |attachment|
    attachment.id if attachment.external_url.present?
  end
  blobs = attachments.filter_map do |attachment|
    next unless attachment.file.attached?

    blob = attachment.file.blob
    { 'key' => blob.key, 'service' => blob.service_name }
  end.uniq
  {
    'conversation_id' => id,
    'last_message_at' => messages.maximum(:created_at)&.utc&.iso8601,
    'message_ids' => message_ids,
    'attachment_ids' => attachments.pluck(:id),
    'external_attachment_ids' => external_attachment_ids,
    'blobs' => blobs
  }
end

mode = ENV.fetch('RETENTION_MODE')
case mode
when 'plan-expiry'
  cutoff = 36.months.ago
  after_id = Integer(ENV.fetch('RETENTION_AFTER_ID', '0'))
  # A conversation with no messages has no last-message clock and is skipped.
  ids = Message.unscoped.where('conversation_id > ?', after_id)
               .group(:conversation_id).having('MAX(created_at) < ?', cutoff)
               .order(:conversation_id).limit(100).pluck(:conversation_id)
  emit(ids.map { |id| plan_for(id) || { 'conversation_id' => id, 'skipped' => 'conversation_absent' } })
when 'plan-request'
  id = Integer(ENV.fetch('RETENTION_ID'))
  abort 'conversation absent' unless (plan = plan_for(id))
  emit(plan)
when 'apply-expiry', 'apply-request'
  id = Integer(ENV.fetch('RETENTION_ID'))
  reason = mode == 'apply-expiry' ? 'expiry' : 'requested'
  actor = mode == 'apply-expiry' ? 'system:scheduled-retention' : ENV.fetch('RETENTION_ACTOR')
  abort 'invalid requested-removal actor' if reason == 'requested' && !actor.match?(/\Astaff:[0-9]{1,12}\z/)
  # GCS listing and OAuth run before the global write lock. If anything changes
  # before acquisition, rechecking the complete plan aborts without an exclusion.
  preflight = plan_for(id)
  abort "conversation #{id} absent" unless preflight
  blobs = prepared_blobs(preflight)
  exclusion_token = writer_token
  result = nil
  exclusion_name = nil
  begin
    Conversation.transaction do
      # Chatwoot has no messages→conversations foreign key, so locking only the
      # conversation row would not prevent a new message during this operation.
      # Fail quickly if the tables are busy; GCS listing and OAuth ran above.
      ActiveRecord::Base.connection.execute("SET LOCAL lock_timeout = '2s'")
      ActiveRecord::Base.connection.execute('LOCK TABLE messages, attachments IN SHARE ROW EXCLUSIVE MODE')
      conversation = Conversation.lock.find_by(id: id)
      abort "conversation #{id} absent" unless conversation

      plan = plan_for(id)
      abort "conversation #{id} changed during preflight" unless plan == preflight
      abort "conversation #{id} has external media requiring a source-specific purge" unless plan['external_attachment_ids'].empty?
      if reason == 'expiry' && (!plan['last_message_at'] || Time.iso8601(plan['last_message_at']) >= 36.months.ago)
        abort "conversation #{id} is no longer past the 36-month cutoff"
      end
      # The table locks keep the last-message clock stable while the immutable
      # exclusion is written. This blocks new message writes until deletion commits.
      manifest, name, generation = record_exclusion(plan, reason, actor, blobs, exclusion_token)
      exclusion_name = name
      ids = manifest.fetch('message_ids')
      Attachment.where(message_id: ids).find_each(&:destroy!)
      Message.unscoped.where(id: ids).find_each(&:destroy!)
      conversation.destroy!
      result = { 'manifest' => name, 'generation' => generation, 'conversation_id' => id,
                 'message_ids' => manifest.fetch('message_ids'),
                 'attachment_ids' => manifest.fetch('attachment_ids'),
                 'blobs' => manifest.fetch('blobs') }
    end
    result.fetch('blobs').each do |blob|
      ActiveStorage::Blob.find_by(key: blob.fetch('key'))&.purge
    end
    remaining = {
      'conversations' => Conversation.where(id: id).count,
      'messages' => Message.unscoped.where(id: result.fetch('message_ids')).count,
      'attachments' => Attachment.where(id: result.fetch('attachment_ids')).count,
      'blobs' => ActiveStorage::Blob.where(key: result.fetch('blobs').map { |blob| blob.fetch('key') }).count
    }
    raise "deletion incomplete: #{remaining}" unless remaining.values.all?(&:zero?)
    outcome = { 'exclusion' => result.fetch('manifest'), 'conversation_id' => id, 'actor' => actor,
                'action_at' => Time.now.utc.iso8601, 'remaining' => remaining,
                'objects' => result.fetch('blobs').map do |blob|
                  { 'key' => blob.fetch('key'), 'generations' => blob['service'] == 'google' ?
                      object_generations(blob.fetch('key'), media_token) : [] }
                end }
    outcome_name = result.fetch('manifest').sub('exclusions/', 'outcomes/')
    upload_manifest(outcome_name, outcome)
    emit(result.except('blobs', 'message_ids', 'attachment_ids').merge('outcome' => outcome_name))
  rescue StandardError => error
    if exclusion_name
      failure_name = exclusion_name.sub('exclusions/', 'outcomes/').sub('.json', '-failure.json')
      begin
        upload_manifest(failure_name, { 'exclusion' => exclusion_name, 'conversation_id' => id, 'actor' => actor,
                                        'action_at' => Time.now.utc.iso8601, 'error_class' => error.class.name })
      rescue StandardError => upload_error
        warn "failed to record deletion error: #{upload_error.class}"
      end
    end
    raise
  end
when 'replay'
  # Replaying an exclusion must never delete from the production media bucket.
  # Drop queued Chatwoot/ActiveStorage jobs in this isolated process, then remove
  # database blob records only. The restored service is not reachable yet.
  ActiveJob::Base.queue_adapter = :test
  manifest = JSON.parse(Base64.strict_decode64(ENV.fetch('RETENTION_MANIFEST_B64')))
  id = Integer(manifest.fetch('conversation_id'))
  planned_messages = manifest.fetch('message_ids').map { |value| Integer(value) }
  planned_attachments = manifest.fetch('attachment_ids').map { |value| Integer(value) }
  planned_keys = manifest.fetch('blobs').map { |blob| blob.fetch('key') }

  Conversation.transaction do
    conversation = Conversation.lock.find_by(id: id)
    current_messages = Message.unscoped.where(conversation_id: id).order(:id).pluck(:id)
    # Destroy synchronously. Chatwoot's ordinary Conversation#destroy! enqueues
    # message removal through destroy_async, which is not a restore barrier.
    ids = (current_messages + planned_messages).uniq
    Attachment.where(message_id: ids).find_each(&:destroy!)
    Message.unscoped.where(id: ids).find_each(&:destroy!)
    conversation&.destroy!
  end

  planned_keys.each do |key|
    blob = ActiveStorage::Blob.find_by(key: key)
    blob&.destroy!
  end
  remaining = {
    'conversations' => Conversation.where(id: id).count,
    'messages' => Message.unscoped.where(id: planned_messages).count,
    'attachments' => Attachment.where(id: planned_attachments).count,
    'storage_links' => ActiveStorage::Attachment.where(record_type: 'Attachment', record_id: planned_attachments).count,
    'blobs' => ActiveStorage::Blob.where(key: planned_keys).count
  }
  abort "deletion incomplete: #{remaining}" unless remaining.values.all?(&:zero?)

  emit({ 'conversation_id' => id, 'remaining' => remaining })
else
  abort "unknown retention mode: #{mode}"
end
