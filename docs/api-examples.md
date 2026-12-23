# API examples

These examples use Windows PowerShell 5.1 syntax and the request shapes checked in `contracts/openapi.json` and `src/ledgerflow/api`. Replace the URL, merchant ID, payment ID, and secret placeholders with values from the same local run. Amounts are integer pence. These commands only call the local simulator.

The examples use `Invoke-RestMethod`, `ConvertTo-Json`, and `WebRequestSession`, which are available in Windows PowerShell 5.1. A normal payment and financial request returns `202`; payout approval returns `200`.

## Get local credentials

For a demo merchant and separate human users, bootstrap first, then print the local credentials file. The file contains secrets:

```powershell
docker compose exec -T api ledgerflow bootstrap --demo
docker compose exec -T api ledgerflow demo credentials
```

Use the printed `merchant_id`, `api_key`, and `users` usernames/passwords below. The demo bootstrap stores the API key digest in PostgreSQL and writes the raw demo credentials to the configured local secrets directory. The command prints those local credentials on request. For a non-demo merchant, `ledgerflow bootstrap --org 'Example Org' --merchant 'Example Shop' --json` prints the new API key once in its output.

## Create and retry a payment

```powershell
$BaseUrl = 'http://127.0.0.1:8100'
$MerchantId = '<MERCHANT_ID>'
$ApiKey = '<MERCHANT_API_KEY>'
$PaymentBody = @{
    order_reference = 'WB-1042'
    amount_minor = 12500
    currency = 'GBP'
    payment_method = 'sim_success'
} | ConvertTo-Json
$PaymentHeaders = @{
    Authorization = "Bearer $ApiKey"
    'Idempotency-Key' = 'willow-WB-1042-capture-1'
}

$Accepted = Invoke-RestMethod -Method Post `
    -Uri "$BaseUrl/v1/merchants/$MerchantId/payments" `
    -Headers $PaymentHeaders `
    -ContentType 'application/json' `
    -Body $PaymentBody
$Accepted
```

Repeat exactly the same request and key to get the saved response again:

```powershell
$Repeated = Invoke-RestMethod -Method Post `
    -Uri "$BaseUrl/v1/merchants/$MerchantId/payments" `
    -Headers $PaymentHeaders `
    -ContentType 'application/json' `
    -Body $PaymentBody
$Repeated
```

Change the body but keep the key to receive a conflict. In Windows PowerShell 5.1, the response body for an HTTP error is available through `Exception.Response` streams, so this example shows the status code without depending on newer `-SkipHttpErrorCheck` support:

```powershell
$ChangedBody = @{
    order_reference = 'WB-1042'
    amount_minor = 12501
    currency = 'GBP'
    payment_method = 'sim_success'
} | ConvertTo-Json
try {
    Invoke-RestMethod -Method Post `
        -Uri "$BaseUrl/v1/merchants/$MerchantId/payments" `
        -Headers $PaymentHeaders `
        -ContentType 'application/json' `
        -Body $ChangedBody
} catch {
    $_.Exception.Response.StatusCode.value__
}
```

Fetch the accepted payment ID from `$Accepted.payment_id`:

```powershell
$PaymentId = $Accepted.payment_id
Invoke-RestMethod -Method Get `
    -Uri "$BaseUrl/v1/merchants/$MerchantId/payments/$PaymentId" `
    -Headers @{ Authorization = "Bearer $ApiKey" }
```

## Sign in as operator and request a refund and payout

Login returns a CSRF token in JSON and sets the `lf_session` cookie. `WebRequestSession` keeps the cookie for later calls. Each mutation sends the returned token in `X-CSRF-Token`.

```powershell
$OperatorUsername = 'willow-operator'
$OperatorPassword = '<OPERATOR_PASSWORD>'
$OperatorWeb = New-Object Microsoft.PowerShell.Commands.WebRequestSession
$OperatorLoginBody = @{
    username = $OperatorUsername
    password = $OperatorPassword
} | ConvertTo-Json
$Operator = Invoke-RestMethod -Method Post `
    -Uri "$BaseUrl/v1/auth/login" `
    -WebSession $OperatorWeb `
    -ContentType 'application/json' `
    -Body $OperatorLoginBody
$OperatorCsrf = $Operator.csrf_token
$OperatorHeaders = @{ 'X-CSRF-Token' = $OperatorCsrf }
```

Request a 2,500-pence refund. Use a new idempotency key for each distinct financial command:

```powershell
$RefundBody = @{ amount_minor = 2500 } | ConvertTo-Json
$Refund = Invoke-RestMethod -Method Post `
    -Uri "$BaseUrl/v1/merchants/$MerchantId/payments/$PaymentId/refunds" `
    -WebSession $OperatorWeb `
    -Headers ($OperatorHeaders + @{ 'Idempotency-Key' = 'willow-WB-1042-refund-1' }) `
    -ContentType 'application/json' `
    -Body $RefundBody
$Refund
```

Request a payout. The API creates an `awaiting_approval` payout and reservation; it does not call the provider until a different authorised user approves it.

```powershell
$PayoutBody = @{ amount_minor = 9750 } | ConvertTo-Json
$Payout = Invoke-RestMethod -Method Post `
    -Uri "$BaseUrl/v1/merchants/$MerchantId/payouts" `
    -WebSession $OperatorWeb `
    -Headers ($OperatorHeaders + @{ 'Idempotency-Key' = 'willow-WB-1042-payout-1' }) `
    -ContentType 'application/json' `
    -Body $PayoutBody
$Payout
```

## Approve as a second person

The demo bootstrap creates `willow-reviewer` with a distinct password. Sign in with a separate web session, then approve the payout with a new idempotency key.

```powershell
$ReviewerWeb = New-Object Microsoft.PowerShell.Commands.WebRequestSession
$ReviewerLoginBody = @{
    username = 'willow-reviewer'
    password = '<REVIEWER_PASSWORD>'
} | ConvertTo-Json
$Reviewer = Invoke-RestMethod -Method Post `
    -Uri "$BaseUrl/v1/auth/login" `
    -WebSession $ReviewerWeb `
    -ContentType 'application/json' `
    -Body $ReviewerLoginBody
$ReviewerHeaders = @{
    'X-CSRF-Token' = $Reviewer.csrf_token
    'Idempotency-Key' = 'willow-WB-1042-payout-approve-1'
}

Invoke-RestMethod -Method Post `
    -Uri "$BaseUrl/v1/merchants/$MerchantId/payouts/$($Payout.payout_id)/approve" `
    -WebSession $ReviewerWeb `
    -Headers $ReviewerHeaders `
    -ContentType 'application/json' `
    -Body '{}'
```

Approval checks that the reviewer differs from the requester and rechecks available funds and unresolved reconciliation holds. The API key is not used for approval.

## Import a statement and start a reconciliation run

This uses the simulator as the statement source. It creates an asynchronous import job; wait for it to report `imported` before starting a run. Replace `<START_UTC>` and `<END_UTC>` with an offset-aware half-open interval that covers the provider activity in this local run.

```powershell
$Start = '<START_UTC>'
$End = '<END_UTC>'
$StatementBody = @{
    source = 'simulator'
    period_start = $Start
    period_end = $End
} | ConvertTo-Json
$StatementHeaders = @{ 'X-CSRF-Token' = $OperatorCsrf }
$Import = Invoke-RestMethod -Method Post `
    -Uri "$BaseUrl/v1/merchants/$MerchantId/statements/import" `
    -WebSession $OperatorWeb `
    -Headers $StatementHeaders `
    -ContentType 'application/json' `
    -Body $StatementBody
$Import
```

Poll the returned import job with a short interval and a deadline, then submit its statement ID:

```powershell
$ImportDeadline = (Get-Date).AddMinutes(2)
$ImportStatus = Invoke-RestMethod -Method Get `
    -Uri "$BaseUrl/v1/merchants/$MerchantId/statement-imports/$($Import.import_id)" `
    -WebSession $OperatorWeb
while ($ImportStatus.status -in @('queued', 'running')) {
    if ((Get-Date) -ge $ImportDeadline) {
        throw 'Statement import did not finish before the deadline.'
    }
    Start-Sleep -Seconds 1
    $ImportStatus = Invoke-RestMethod -Method Get `
        -Uri "$BaseUrl/v1/merchants/$MerchantId/statement-imports/$($Import.import_id)" `
        -WebSession $OperatorWeb
}
if ($ImportStatus.status -ne 'imported') {
    throw "Statement import ended with status $($ImportStatus.status)"
}

$RunBody = @{ statement_id = $ImportStatus.statement_id } | ConvertTo-Json
$Run = Invoke-RestMethod -Method Post `
    -Uri "$BaseUrl/v1/merchants/$MerchantId/reconciliation-runs" `
    -WebSession $OperatorWeb `
    -Headers $StatementHeaders `
    -ContentType 'application/json' `
    -Body $RunBody
$Run
```

For a local CSV upload, use `source = 'csv'`, include `statement_identifier`, positive `revision`, `currency = 'GBP'`, `opening_balance_minor`, `closing_balance_minor`, and `csv` text, plus the same period fields. The expected columns and sign rules are in `src/ledgerflow/domain/reconciliation.py`. Add `?dry_run=true` to validate without saving a job.
