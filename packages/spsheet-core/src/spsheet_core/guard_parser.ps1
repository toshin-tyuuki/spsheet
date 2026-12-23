# The input is data. Never invoke the script block or evaluate expressions.
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$tokens = $errorsFound = $null
$tree = [System.Management.Automation.Language.Parser]::ParseInput(
    [Console]::In.ReadToEnd(), [ref]$tokens, [ref]$errorsFound)
if ($errorsFound.Count) {
    $where = $errorsFound[0].Extent
    [Console]::Out.Write("$($where.StartLineNumber) $($where.StartColumnNumber)")
    exit 2
}
function LiteralText($node) {
    if ($node -is [System.Management.Automation.Language.StringConstantExpressionAst]) {
        return $node.Value
    }
    return $node.Extent.Text
}
$items = foreach ($node in $tree.FindAll({param($n) $true}, $true)) {
    switch ($node.GetType().Name) {
        CommandAst {
            $words = @(foreach ($part in $node.CommandElements) {
                if ($part -is [System.Management.Automation.Language.CommandParameterAst]) {
                    $param = @{text=$part.Extent.Text; parameter=$part.ParameterName}
                    if ($part.Argument) { $param.argument = LiteralText $part.Argument }
                    $param
                } elseif ($part -is [System.Management.Automation.Language.ArrayLiteralAst]) {
                    @{text=$part.Extent.Text; values=@(foreach ($element in $part.Elements) { LiteralText $element })}
                } else { LiteralText $part }
            })
            $record = @{words=$words}
            $pipeline = $node.Parent.PipelineElements
            if ($pipeline.Count -eq 2 -and $pipeline[1] -eq $node -and
                $pipeline[0].Expression -is [System.Management.Automation.Language.StringConstantExpressionAst]) {
                $record.stdin = $pipeline[0].Expression.Value
            }
            $record
        }
        FileRedirectionAst { @{output=(LiteralText $node.Location)} }
        AssignmentStatementAst { @{assignment=$node.Left.Extent.Text} }
        InvokeMemberExpressionAst {
            if ($node.Member.Value -eq 'SetEnvironmentVariable' -and $node.Arguments.Count) {
                @{assignment=(LiteralText $node.Arguments[0])}
            } elseif ($node.Member.Value -eq 'GetEnvironmentVariable' -and $node.Arguments.Count) {
                @{variable=(LiteralText $node.Arguments[0])}
            } elseif ($node.Member.Value -eq 'GetEnvironmentVariables') {
                @{variable='env:'}
            }
        }
        VariableExpressionAst {
            if ($node.VariablePath.IsDriveQualified) { @{variable=$node.VariablePath.UserPath} }
        }
    }
}
[Console]::WriteLine([System.Text.Json.JsonSerializer]::Serialize([object[]]@($items), [object[]]))
