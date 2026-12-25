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
# Variables holding literal text at this point of the source, in reading order.
$vars = @{}
function LiteralText($node) {
    if ($node -is [System.Management.Automation.Language.StringConstantExpressionAst]) {
        return $node.Value
    }
    if ($node -is [System.Management.Automation.Language.ExpandableStringExpressionAst]) {
        return [regex]::Replace($node.Value, '(?<!`)\$(?:(\w+)\b(?!:)|\{(\w+)\})', {
            param($found)
            $name = $found.Groups[1].Value + $found.Groups[2].Value
            if ($vars.ContainsKey($name)) { $vars[$name] } else { $found.Value }
        })
    }
    if (IsKnown $node) { return $vars[$node.VariablePath.UserPath] }
    return $node.Extent.Text
}
function IsKnown($node) {
    $node -is [System.Management.Automation.Language.VariableExpressionAst] -and
        $vars.ContainsKey($node.VariablePath.UserPath)
}
function SetVariable($variable, $value) {
    if ($variable -isnot [System.Management.Automation.Language.VariableExpressionAst]) { return }
    $name = $variable.VariablePath.UserPath
    if ($value -is [System.Management.Automation.Language.StringConstantExpressionAst] -or
        $value -is [System.Management.Automation.Language.ExpandableStringExpressionAst]) {
        $vars[$name] = LiteralText $value
    } else { $vars.Remove($name) }
}
# Functions defined here that write files and start nothing else. Multi-line text passed to them is
# document content, not a location. Any other function, such as one that only reads, keeps every argument.
$editors, $others = $tree.FindAll({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst]}, $true).Where({
    -not $_.Body.Find({param($n) ($n -is [System.Management.Automation.Language.CommandAst] -and
        $n.GetCommandName() -notin 'get-content', 'set-content', 'write-host', 'write-output') -or
        ($n -is [System.Management.Automation.Language.TypeExpressionAst] -and $n.TypeName.FullName -notmatch
            '^(System\.)?(IO\.(File|Path)|String(Comparison)?|Int(32)?|Environment|Text\.(UTF8)?Encoding|(Text\.RegularExpressions\.)?Regex)$')}, $true) -and
    $_.Body.Find({param($n) ($n -is [System.Management.Automation.Language.CommandAst] -and
        $n.GetCommandName() -eq 'set-content') -or
        ($n -is [System.Management.Automation.Language.InvokeMemberExpressionAst] -and
            $n.Member.Value -match '^(Write|Append)')}, $true)
}, 'Split')
$editors = @($editors.Name).Where({$_ -notin $others.Name})
function ArgumentText($node, $editing, $text = (LiteralText $node)) {
    if (-not $editing) { return $text }
    if ((IsKnown $node) -and $text.Contains("`n")) { return '' }
    $bodies = $node.FindAll({param($n) $n.GetType().Name -in 'StringConstantExpressionAst', 'ExpandableStringExpressionAst' -and
        $n.Value.Contains("`n")}, $true)
    foreach ($body in $bodies) {
        if ($body -eq $node) { return '' }
        $text = $text.Replace($body.Extent.Text, "''")
    }
    $text
}
# These take the files to change from the pipeline.
$changers = 'remove-item', 'ri', 'rm', 'rmdir', 'rd', 'del', 'erase', 'move-item', 'mi', 'mv', 'move',
    'rename-item', 'rni', 'ren', 'clear-content', 'clc'
$items = foreach ($node in $tree.FindAll({param($n) $true}, $true)) {
    switch ($node.GetType().Name) {
        CommandAst {
            $editing = $node.GetCommandName() -in $editors
            $words = @(foreach ($part in $node.CommandElements) {
                if ($part -is [System.Management.Automation.Language.CommandParameterAst]) {
                    $param = @{text=(ArgumentText $part $editing $part.Extent.Text); parameter=$part.ParameterName}
                    if ($part.Argument) { $param.argument = ArgumentText $part.Argument $editing }
                    $param
                } elseif ($part -is [System.Management.Automation.Language.ArrayLiteralAst]) {
                    @{text=(ArgumentText $part $editing $part.Extent.Text)
                        values=@(foreach ($element in $part.Elements) { ArgumentText $element $editing })}
                } else { ArgumentText $part $editing }
            })
            $pipeline = $node.Parent.PipelineElements
            $source = if ($pipeline.Count -gt 1 -and $pipeline[0] -ne $node) { $pipeline[0] }
            if ($source -and $node.GetCommandName() -in $changers) {
                $words += @(if ($source.Expression) { LiteralText $source.Expression } else {
                    foreach ($part in $source.CommandElements | Select-Object -Skip 1) {
                        if ($part -isnot [System.Management.Automation.Language.CommandParameterAst]) { LiteralText $part }
                    }
                })
            }
            $record = @{words=$words}
            if ($pipeline.Count -eq 2 -and $source.Expression -and ((IsKnown $source.Expression) -or
                $source.Expression -is [System.Management.Automation.Language.StringConstantExpressionAst])) {
                $record.stdin = LiteralText $source.Expression
            }
            $record
        }
        FileRedirectionAst { @{output=(LiteralText $node.Location)} }
        AssignmentStatementAst {
            @{assignment=$node.Left.Extent.Text}
            SetVariable $node.Left $(if ($node.Operator -eq 'Equals') { $node.Right.Expression })
        }
        ForEachStatementAst { SetVariable $node.Variable $node.Condition.PipelineElements[0].Expression }
        InvokeMemberExpressionAst {
            if ($node.Member.Value -eq 'SetEnvironmentVariable' -and $node.Arguments.Count) {
                @{assignment=(LiteralText $node.Arguments[0])}
            } elseif ($node.Member.Value -eq 'GetEnvironmentVariable' -and $node.Arguments.Count) {
                @{variable=(LiteralText $node.Arguments[0])}
            } elseif ($node.Member.Value -eq 'GetEnvironmentVariables') {
                @{variable='env:'}
            } elseif ($node.Static -and $node.Arguments.Count -and "$($node.Expression.TypeName)" -match
                '^(System\.)?IO\.(File|Directory|FileStream|StreamWriter|StreamReader)$') {
                $method = [string]$node.Member.Value
                $first = LiteralText $node.Arguments[0]
                $reads = $method -match '^(Read|Exists|Get|Enumerate|OpenRead|OpenText|Copy)' -or
                    $Matches[2] -eq 'StreamReader' -or "$($node.Arguments[2])" -match "\bRead['`"]?$"
                if ($reads) { @{input=$first} } else { @{output=$first} }
                if ($method -in 'Copy', 'Move', 'Replace') { @{output=(LiteralText $node.Arguments[1])} }
            }
        }
        VariableExpressionAst {
            if ($node.VariablePath.IsDriveQualified) { @{variable=$node.VariablePath.UserPath} }
        }
    }
}
[Console]::WriteLine([System.Text.Json.JsonSerializer]::Serialize([object[]]@($items), [object[]]))
