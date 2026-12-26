targetScope = 'resourceGroup'

// Mail for the failures FA cannot report itself (stage): every other alert goes FA API -> assistant -> Teams relay ->
// owner, so only a break in that chain is mailed. Nothing here needs FA to work, and no other rule uses this action
// group. The address is a required parameter and stays out of the repo
// (this folder is published). Azure asks a new address for a one-time code within 30 minutes of the first deployment:
// https://learn.microsoft.com/azure/azure-monitor/alerts/action-groups
param location string = resourceGroup().location
param workspaceName string = 'log-fa-stage'
param appInsightsName string = 'appi-fa-stage'
param apiAppName string = 'ca-fa-behavior-stage'
param relayAgentName string = 'fa-teams-relay-stage-a'
@description('The assistant that answers the stage alerts.')
param assistantName string = 'fa-stage-a'
param environmentTag string = 'stage'
@description('Who gets the mail.')
param ownerEmail string
@description('False stops the paid probes and every rule without deleting anything.')
param enabled bool = true
@description('Only for a test: a path the API does not have makes the API rule fire without stopping the API.')
param probePath string = '/healthz'
@description('Seconds between two probes from one location. Five locations at US$0.0005 a probe (West US 3, 2026-12-26): 900 is about US$7.20 a month, 300 about US$21.60.')
@allowed([300, 900])
param probeFrequency int = 900

var tags = {
  workload: 'hosted-sandbox-poc'
  architecture: 'outage-email'
  environment: environmentTag
}

resource workspace 'Microsoft.OperationalInsights/workspaces@2023-09-01' existing = {
  name: workspaceName
}
resource appInsights 'Microsoft.Insights/components@2020-02-02' existing = {
  name: appInsightsName
}
resource api 'Microsoft.App/containerApps@2026-01-01' existing = {
  name: apiAppName
}

// Azure sends the same description when the alert starts and when it ends, so it opens by telling the two apart.
var mailIntro = '主旨寫 Fired 是發生了，寫 Resolved 是已恢復，下面是發生時的說明。信中時間是 UTC，加 8 小時是台北時間。'

module mail 'br/public:avm/res/insights/action-group:0.8.0' = {
  name: 'outage-email-group'
  params: {
    name: 'ag-fa-outage-email-${environmentTag}'
    groupShortName: 'FA outage'
    emailReceivers: [{name: 'owner', emailAddress: ownerEmail, useCommonAlertSchema: true}]
    tags: tags
    enableTelemetry: false
  }
}

module probe 'br/public:avm/res/insights/webtest:0.3.2' = {
  name: 'outage-email-probe'
  params: {
    name: 'probe-fa-api-${environmentTag}'
    webTestName: 'probe-fa-api-${environmentTag}'
    location: location
    appInsightResourceId: appInsights.id
    request: {
      RequestUrl: 'https://${api.properties.configuration.ingress.fqdn}${probePath}'
      HttpVerb: 'GET'
      ParseDependentRequests: false
    }
    validationRules: {ExpectedHttpStatusCode: 200}
    frequency: probeFrequency
    enabled: enabled
    tags: tags
    enableTelemetry: false
  }
}

// Azure puts a metric rule's name in the mail's subject, so the name is the sentence the owner reads first.
module apiDown 'br/public:avm/res/insights/metric-alert:0.4.1' = {
  name: 'outage-email-api'
  params: {
    name: 'FA ${environmentTag} 的 API 停了'
    alertDescription: '${mailIntro}FA 的 API 從外面多個地點都連不上。影響：助理不能回覆，排程和告警不會處理，Teams 也收不到 FA 的通知。下一步：如果正在部署新版，先等 Resolved 的信；不是的話，到 https://portal.azure.com/#resource${api.id} 看 ${apiAppName} 有沒有在執行。'
    severity: 1
    scopes: [probe.outputs.resourceId, appInsights.id]
    criteria: {
      'odata.type': 'Microsoft.Azure.Monitor.WebtestLocationAvailabilityCriteria'
      componentResourceId: appInsights.id
      webTestResourceId: probe.outputs.resourceId
      failedLocationCount: 3
    }
    evaluationFrequency: 'PT5M'
    windowSize: 'PT30M' // twice the slower frequency: one late probe does not end the alert and start another mail
    actions: [mail.outputs.resourceId]
    enabled: enabled
    tags: tags
    enableTelemetry: false
  }
}

// Each query gives one row while its failure lasts. They look at the last tries, not at a share of an hour, so a quiet
// day is judged too; two days is the longest a log rule may look back, after which silence reads as recovered.
var logRules = [
  {
    // One `FA_..._RELAY status=... state=...` or `outcome=...` line per try (native_card_notice.py). The API tries a
    // message up to three times. FA_CARD_UPDATE only repaints an old card, which Teams may refuse for that card alone.
    name: 'alert-fa-relay-undelivered-${environmentTag}'
    title: 'FA ${environmentTag} 的 Teams 通知送不出去'
    description: '${mailIntro}最近兩次送通知到 Teams 都失敗，同一則通知重送也算一次。影響：批准卡、排程結果和告警可能都沒送到。下一步：先到工作台看有沒有等你批准的事，再到 Foundry 看 ${relayAgentName} 是否正常。之後有通知送成功，或兩天內都沒有新的通知要送，會再寄一封 Resolved 的信。'
    query: $'''ContainerAppConsoleLogs
| where ContainerAppName == '${apiAppName}' and Log matches regex @'\bFA_[A-Z_]+_RELAY (status|outcome)='
| where Log !has 'FA_CARD_UPDATE_RELAY'
| top 2 by TimeGenerated
| summarize failed = countif(Log !has 'state=sent')
| where failed == 2'''
  }
  {
    // This assistant answers the alerts, and the API writes to Teams only after it has reached it (native_alerts.py
    // `dispatch`), so its own outage is not told there. In 30 days of stage and dev no assistant failed twice in a row.
    // A call that times out may leave no request record, so an alert the API could not hand over three times counts too;
    // the 75 minutes outlast stage's longest wait between two tries (FA_ALERT_RETRY_BACKOFF_MAX_SECONDS, 3900).
    name: 'alert-fa-assistant-unreachable-${environmentTag}'
    title: 'FA ${environmentTag} 的助理叫不動'
    description: '${mailIntro}最近三次呼叫助理 ${assistantName} 都失敗，或同一個告警連續三次交不出去。影響：助理可能不能回覆，排程和告警也可能沒有人處理。下一步：如果正在部署新版，先等 Resolved 的信；不是的話，到 Foundry 看 ${assistantName} 是否正常；助理正常的話，是那個告警自己卡住了。之後恢復正常，或兩天內都沒有人呼叫它，會再寄一封 Resolved 的信。'
    query: $'''AppRequests
| where AppRoleName == 'agentsv2' and Name == 'invoke_agent' and tostring(Properties['gen_ai.agent.name']) == '${assistantName}'
| top 3 by TimeGenerated
| summarize failed = countif(Success == false)
| where failed == 3
| union (ContainerAppConsoleLogs
  | where TimeGenerated > ago(75m) and ContainerAppName == '${apiAppName}'
  | summarize failed = max(toint(extract(@'FA_ALERT_CLOCK_BACKOFF .*failures=(\d+)', 1, Log)))
  | where failed >= 3)'''
  }
]

module logRule 'br/public:avm/res/insights/scheduled-query-rule:0.6.1' = [for rule in logRules: {
  name: rule.name
  params: {
    name: rule.name
    alertDisplayName: rule.title
    alertDescription: rule.description
    location: location
    severity: 1
    scopes: [workspace.id]
    evaluationFrequency: 'PT15M'
    windowSize: 'PT15M'
    queryTimeRange: 'P2D'
    criterias: {
      allOf: [
        {
          query: rule.query
          timeAggregation: 'Count'
          operator: 'GreaterThan'
          threshold: 0
          failingPeriods: {numberOfEvaluationPeriods: 1, minFailingPeriodsToAlert: 1}
        }
      ]
    }
    actions: {
      actionGroupResourceIds: [mail.outputs.resourceId]
      actionProperties: {'Email.Subject': '${rule.title}（\${data.essentials.monitorCondition}）'}
    }
    enabled: enabled
    tags: tags
    enableTelemetry: false
  }
}]
