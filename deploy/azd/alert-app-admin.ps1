# FA 告警入口的 Entra 設定，給 Entra 管理員執行（需要 Application Administrator 或 Global Administrator）。
#
# 執行：az login --tenant @@TENANT@@ --allow-no-subscriptions
#       pwsh -File alert-app-admin.ps1
# 也可以上傳到 Azure Cloud Shell 執行。重複執行沒關係，已經有的不會再做。
#
# 它只做這些事：
#   1. 建一個只當 audience 的應用程式 @@UNIQUE_NAME@@，沒有密碼，也不要求任何 API 權限。
#   2. 在它上面定義 app role ActionGroupsSecureWebhook。
#   3. 把這個 role 指派給 Microsoft 的「AZNS AAD Webhook」服務主體（租用戶沒有就先建立）。
#   4. 把同一個服務主體和 Team 主人（@@TEAM_OWNER@@）設為這個應用程式的 owner。少了任何一個，主人都建不了 secure webhook。
# 官方說明：https://learn.microsoft.com/azure/azure-monitor/alerts/action-groups#configure-authentication-for-secure-webhook

$ErrorActionPreference = 'Stop'
$tenant = '@@TENANT@@'
$aznsAppId = '461e8683-5575-4561-ac7f-899cc907d62a'
$appBody = @'
@@APP_BODY@@
'@

if ((az account show --query tenantId -o tsv) -ne $tenant) { throw "請先執行 az login --tenant $tenant --allow-no-subscriptions" }
$token = az account get-access-token --resource-type ms-graph --query accessToken -o tsv
if (-not $token) { throw '拿不到 Microsoft Graph 的 token，請重新 az login' }

function Invoke-Graph([string]$Method, [string]$Path, $Body, [hashtable]$Extra = @{}) {
    $call = @{ Method = $Method; Uri = "https://graph.microsoft.com/v1.0$Path"
               Headers = @{ Authorization = "Bearer $token" } + $Extra }
    if ($Body) {
        $call.ContentType = 'application/json'
        $call.Body = if ($Body -is [string]) { $Body } else { $Body | ConvertTo-Json -Compress }
    }
    Invoke-RestMethod @call
}

function Get-OrCreatePrincipal([string]$AppId) {
    $found = (Invoke-Graph GET ('/servicePrincipals?$filter=appId%20eq%20''{0}''' -f $AppId)).value
    if ($found) { return $found[0].id }
    (Invoke-Graph POST '/servicePrincipals' @{ appId = $AppId }).id
}

$appPath = "/applications(uniqueName='@@UNIQUE_NAME@@')"
Invoke-Graph PATCH $appPath $appBody @{ Prefer = 'create-if-missing' } | Out-Null
$app = Invoke-Graph GET $appPath
$audience = "api://$($app.appId)"
if ($app.identifierUris -notcontains $audience) {
    Invoke-Graph PATCH "/applications/$($app.id)" @{ identifierUris = @(@($app.identifierUris) + $audience | Where-Object { $_ }) } | Out-Null
}
$resource = Get-OrCreatePrincipal $app.appId
$azns = Get-OrCreatePrincipal $aznsAppId

$owners = (Invoke-Graph GET "/applications/$($app.id)/owners").value
foreach ($principal in $azns, '@@TEAM_OWNER@@') {
    if ($owners.id -notcontains $principal) {
        Invoke-Graph POST "/applications/$($app.id)/owners/`$ref" @{ '@odata.id' = "https://graph.microsoft.com/v1.0/directoryObjects/$principal" } | Out-Null
    }
}

$roleId = ($app.appRoles | Where-Object { $_.value -eq 'ActionGroupsSecureWebhook' }).id
$assigned = (Invoke-Graph GET "/servicePrincipals/$resource/appRoleAssignedTo").value |
    Where-Object { $_.principalId -eq $azns -and $_.appRoleId -eq $roleId }
if (-not $assigned) {
    Invoke-Graph POST "/servicePrincipals/$resource/appRoleAssignedTo" @{ principalId = $azns; resourceId = $resource; appRoleId = $roleId } | Out-Null
}
Write-Host '完成。請通知部署的人重跑 azd hooks run postdeploy。'
