<#
.SYNOPSIS
    Instalador "um comando so" do zCpf-finder para Windows.

.DESCRIPTION
    1. Baixa o codigo do GitHub (se o script foi rodado fora da pasta do projeto).
    2. Instala o Python 3.12 (se faltar, ou se o que existe nao tiver Tkinter) - via winget
       ou pelo instalador oficial do python.org.
    3. Copia o app para %LOCALAPPDATA%\Programs\zCpfFinder, cria nele um ambiente Python
       isolado com as dependencias do requirements.txt e baixa o navegador do Playwright.
    4. Cria atalhos na Area de Trabalho e no Menu Iniciar e registra em "Aplicativos instalados".

    O atalho abre o app pelo pythonw.exe (Python oficial, assinado digitalmente) em vez de um
    .exe gerado na hora: o Controle Inteligente de Aplicativos do Windows 11 e politicas de
    empresa (AppLocker/WDAC) bloqueiam executaveis sem assinatura nem reputacao.

    Nao precisa de administrador: tudo e instalado na pasta do usuario.

.EXAMPLE
    # Sem baixar nada antes (um comando so, no PowerShell):
    irm https://raw.githubusercontent.com/LuixCarlos00/zcpf-finder/main/instalar.ps1 | iex

    # Com o projeto ja baixado: duplo clique em instalar.bat

    # Desinstalar:
    powershell -ExecutionPolicy Bypass -File instalar.ps1 -Desinstalar
#>
param([switch]$Desinstalar)

# Via "irm | iex" o script roda no escopo da janela do usuario: guardamos as preferencias
# para restaura-las no final e nao alterar o comportamento do PowerShell dele.
$PreferenciasOriginais = @{ Erro = $ErrorActionPreference; Progresso = $ProgressPreference }
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # deixa o Invoke-WebRequest muito mais rapido
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

$NomeApp         = 'zCpfFinder'
$NomeAtalho      = 'zCpf-finder'
$Repositorio     = 'LuixCarlos00/zcpf-finder'
$Branch          = 'main'
$VersaoPython    = '3.12.8'
$PastaInstalacao = Join-Path $env:LOCALAPPDATA "Programs\$NomeApp"
$ChaveRegistro   = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\$NomeApp"
# Itens criados pelo uso do app dentro da pasta de instalacao. A reinstalacao NAO apaga:
#   .venv               -> ambiente Python (reaproveitado, so atualiza as bibliotecas)
#   resultados          -> buscas salvas e exportacoes do usuario (src/caminhos.py)
#   .jusbrasil_profile  -> cookies do navegador do Jusbrasil (evita repetir o captcha)
$ItensPreservados = @('.venv', 'resultados', '.jusbrasil_profile')
$Atalhos = @(
    (Join-Path ([Environment]::GetFolderPath('Desktop'))  "$NomeAtalho.lnk"),
    (Join-Path ([Environment]::GetFolderPath('Programs')) "$NomeAtalho.lnk")
)
# Na desinstalacao os resultados sao movidos para ca, para o usuario nao perder as buscas salvas.
$PastaResultadosBackup = Join-Path ([Environment]::GetFolderPath('MyDocuments')) "$NomeAtalho-resultados"

function Etapa([string]$texto) { Write-Host "`n==> $texto" -ForegroundColor Cyan }
function Ok([string]$texto)    { Write-Host "    $texto" -ForegroundColor Green }

# Roda um programa externo e para o script se ele falhar
# (no PowerShell 5, $ErrorActionPreference nao pega codigo de saida de .exe).
function Executar([string]$exe, [string[]]$argumentos) {
    $global:LASTEXITCODE = 0   # evita que um codigo antigo seja lido como resultado deste comando
    & $exe @argumentos
    if ($LASTEXITCODE -ne 0) { throw "Falhou: $exe $($argumentos -join ' ') (codigo $LASTEXITCODE)" }
}

# Acrescenta ao PATH desta janela as pastas novas do sistema/usuario (ex.: Python recem-instalado),
# sem apagar o que ja estava nele.
function Atualizar-Path {
    $atuais = $env:Path -split ';' | Where-Object { $_ }
    foreach ($escopo in 'Machine', 'User') {
        $valor = [Environment]::GetEnvironmentVariable('Path', $escopo)
        if (-not $valor) { continue }
        foreach ($pasta in ([Environment]::ExpandEnvironmentVariables($valor) -split ';')) {
            if ($pasta -and ($atuais -notcontains $pasta)) { $atuais += $pasta }
        }
    }
    $env:Path = $atuais -join ';'
}

# Fecha o app (pythonw.exe da pasta de instalacao) e o navegador do Playwright aberto por ele,
# para os arquivos poderem ser substituidos.
function Parar-App {
    Get-Process -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -and $_.Path.StartsWith($PastaInstalacao, [StringComparison]::OrdinalIgnoreCase) } |
        Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 500
}

# Mensagem clara quando o Windows bloqueia um programa (Smart App Control / AppLocker / WDAC).
function E-BloqueioDePolitica($erro) {
    return "$erro" -match 'pol.tica de controle de aplicativo|Application Control policy|4551'
}

# Move os resultados salvos para Documentos antes de apagar a pasta do app.
function Salvar-Resultados {
    $resultados = Join-Path $PastaInstalacao 'resultados'
    if (-not (Test-Path $resultados)) { return }
    if (-not (Get-ChildItem $resultados -Force | Select-Object -First 1)) { return }
    New-Item -ItemType Directory -Path $PastaResultadosBackup -Force | Out-Null
    Copy-Item (Join-Path $resultados '*') $PastaResultadosBackup -Recurse -Force
    Ok "Resultados salvos em $PastaResultadosBackup"
}

# ------------------------------------------------------------------ desinstalar
function Desinstalar-App {
    Etapa "Desinstalando $NomeAtalho"
    Parar-App
    Salvar-Resultados
    foreach ($atalho in $Atalhos) { Remove-Item $atalho -Force -ErrorAction SilentlyContinue }
    Remove-Item $ChaveRegistro -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item $PastaInstalacao -Recurse -Force -ErrorAction SilentlyContinue
    Ok 'Removido.'
}

function Restaurar-Preferencias {
    $script:ErrorActionPreference = $PreferenciasOriginais.Erro
    $script:ProgressPreference = $PreferenciasOriginais.Progresso
}

if ($Desinstalar) { try { Desinstalar-App } finally { Restaurar-Preferencias }; return }

# ------------------------------------------------------------- codigo-fonte
function Obter-CodigoFonte {
    if ($PSScriptRoot -and (Test-Path (Join-Path $PSScriptRoot 'src\app_tk.py'))) { return $PSScriptRoot }

    Etapa 'Baixando o codigo do GitHub'
    $temp = Join-Path $env:TEMP "$NomeApp-fonte"
    Remove-Item $temp -Recurse -Force -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Path $temp | Out-Null
    $zip = Join-Path $temp 'fonte.zip'
    Invoke-WebRequest "https://github.com/$Repositorio/archive/refs/heads/$Branch.zip" -OutFile $zip -UseBasicParsing
    Expand-Archive $zip -DestinationPath $temp -Force
    $pasta = Get-ChildItem $temp -Directory | Select-Object -First 1
    Ok "Codigo em $($pasta.FullName)"
    return $pasta.FullName
}

# ------------------------------------------------------------------- python
# Retorna @{Exe=...; Args=@(...)} de um Python >= 3.10 COM Tkinter (a interface depende dele), ou $null.
function Encontrar-Python {
    $candidatos = @(
        @{ Exe = 'py';     Args = @('-3.12') },
        @{ Exe = 'py';     Args = @('-3') },
        @{ Exe = 'python'; Args = @() },
        @{ Exe = (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe'); Args = @() }
    )
    # Sem aspas duplas: o PowerShell 5 as remove ao repassar argumentos para um .exe.
    $teste = 'import sys, tkinter; print(''PYOK'', sys.version_info[0], sys.version_info[1])'
    foreach ($c in $candidatos) {
        $argumentos = @($c.Args) + @('-c', $teste)
        try { $saida = & $c.Exe @argumentos 2>&1 } catch { continue }
        # "python" pode ser o atalho da Microsoft Store, que nao executa nada: o regex descarta.
        if ("$saida" -match 'PYOK 3 (\d+)' -and [int]$Matches[1] -ge 10) { return $c }
    }
    return $null
}

function Instalar-Python {
    Etapa "Instalando Python $VersaoPython (somente para o seu usuario)"
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        & winget install -e --id Python.Python.3.12 --scope user --silent `
            --accept-package-agreements --accept-source-agreements
    }
    Atualizar-Path
    if (Encontrar-Python) { return }

    # Sem winget (ou se ele falhou): instalador oficial, silencioso, sem precisar de admin.
    $instalador = Join-Path $env:TEMP "python-$VersaoPython-amd64.exe"
    Invoke-WebRequest "https://www.python.org/ftp/python/$VersaoPython/python-$VersaoPython-amd64.exe" `
        -OutFile $instalador -UseBasicParsing
    # O instalador e um programa grafico: "&" nao esperaria ele terminar. Start-Process -Wait espera.
    $processo = Start-Process $instalador -Wait -PassThru -ArgumentList @(
        '/quiet', 'InstallAllUsers=0', 'PrependPath=1', 'Include_tcltk=1', 'Include_launcher=1')
    if ($processo.ExitCode -ne 0) { throw "O instalador do Python falhou (codigo $($processo.ExitCode))." }
    Atualizar-Path
}

# ------------------------------------------------------------------ atalhos
function Criar-Atalhos([string]$exe, [string]$argumentos) {
    $shell = New-Object -ComObject WScript.Shell
    foreach ($caminho in $Atalhos) {
        $atalho = $shell.CreateShortcut($caminho)
        $atalho.TargetPath = $exe
        $atalho.Arguments = $argumentos
        # O perfil do navegador do Jusbrasil (.jusbrasil_profile) e criado na pasta de trabalho:
        # fixando-a na pasta de instalacao, ele fica num lugar so e sobrevive a reinstalacao.
        $atalho.WorkingDirectory = $PastaInstalacao
        $atalho.Description = 'Busca de CPF no Portal da Transparencia e consulta de CNPJ'
        # Sem IconLocation o Windows usa o icone do pythonw.exe (a "cobrinha" do Python).
        $icone = Join-Path $PastaInstalacao 'src\assets\icone.ico'
        if (Test-Path $icone) { $atalho.IconLocation = "$icone,0" }
        $atalho.Save()
    }
    Ok 'Atalhos criados na Area de Trabalho e no Menu Iniciar'
}

function Registrar-Desinstalador {
    # Script de desinstalacao fica dentro da pasta do app, para o "Aplicativos instalados" do Windows.
    $desinstalador = Join-Path $PastaInstalacao 'desinstalar.ps1'
    # Aspas simples escapadas ('') para caminhos com apostrofo, ex.: C:\Users\D'Avila.
    function Q([string]$s) { "'" + $s.Replace("'", "''") + "'" }
    $linhas = @(
        "`$ErrorActionPreference = 'SilentlyContinue'",
        "`$pasta = $(Q $PastaInstalacao)",
        "`$backup = $(Q $PastaResultadosBackup)",
        'Get-Process | Where-Object { $_.Path -and $_.Path.StartsWith($pasta, [StringComparison]::OrdinalIgnoreCase) } | Stop-Process -Force',
        'Start-Sleep -Milliseconds 500',
        # Preserva as buscas salvas do usuario antes de apagar a pasta.
        '$res = Join-Path $pasta ''resultados''',
        'if ((Test-Path $res) -and (Get-ChildItem $res -Force | Select-Object -First 1)) { New-Item -ItemType Directory -Path $backup -Force | Out-Null; Copy-Item (Join-Path $res ''*'') $backup -Recurse -Force }'
    )
    $linhas += $Atalhos | ForEach-Object { "Remove-Item -LiteralPath $(Q $_) -Force" }
    $linhas += @(
        "Remove-Item -LiteralPath $(Q $ChaveRegistro) -Recurse -Force",
        'Set-Location $env:TEMP',
        "Remove-Item -LiteralPath $(Q $PastaInstalacao) -Recurse -Force"
    )
    $linhas | Set-Content -Path $desinstalador -Encoding UTF8

    New-Item -Path $ChaveRegistro -Force | Out-Null
    $valores = @{
        DisplayName     = $NomeAtalho
        DisplayIcon     = (Join-Path $PastaInstalacao 'src\assets\icone.ico')
        Publisher       = 'Luiz Carlos'
        InstallLocation = $PastaInstalacao
        UninstallString = "powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$desinstalador`""
    }
    foreach ($nome in $valores.Keys) {
        New-ItemProperty -Path $ChaveRegistro -Name $nome -Value $valores[$nome] -PropertyType String -Force | Out-Null
    }
    New-ItemProperty -Path $ChaveRegistro -Name NoModify -Value 1 -PropertyType DWord -Force | Out-Null
    New-ItemProperty -Path $ChaveRegistro -Name NoRepair -Value 1 -PropertyType DWord -Force | Out-Null
}

# ======================================================================= main
try {
    Write-Host "Instalador do $NomeAtalho" -ForegroundColor Yellow

    $origem = Obter-CodigoFonte

    Etapa 'Verificando Python'
    $python = Encontrar-Python
    if (-not $python) {
        Instalar-Python
        $python = Encontrar-Python
        if (-not $python) { throw 'Nao foi possivel instalar o Python. Instale manualmente em https://www.python.org e rode de novo.' }
    }
    Ok "Usando: $($python.Exe) $($python.Args -join ' ')"

    Etapa "Instalando em $PastaInstalacao"
    Parar-App
    if (Test-Path $PastaInstalacao) {
        # Reinstalacao: substitui o codigo e mantem o que e do usuario (ver $ItensPreservados).
        Get-ChildItem $PastaInstalacao -Force | Where-Object { $_.Name -notin $ItensPreservados } |
            Remove-Item -Recurse -Force
    } else {
        New-Item -ItemType Directory -Path $PastaInstalacao | Out-Null
    }
    foreach ($item in @('src', 'requirements.txt')) {
        Copy-Item (Join-Path $origem $item) $PastaInstalacao -Recurse -Force
    }
    # Uma copia local de desenvolvimento pode trazer cache e perfil de navegador dentro de src.
    Get-ChildItem $PastaInstalacao -Recurse -Directory -Force |
        Where-Object { $_.Name -in @('__pycache__', '.jusbrasil_profile') -and $_.FullName -like '*\src\*' } |
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

    Etapa 'Criando ambiente isolado e instalando dependencias (pode levar alguns minutos)'
    $venv = Join-Path $PastaInstalacao '.venv'
    $venvPython = Join-Path $venv 'Scripts\python.exe'
    $venvPythonw = Join-Path $venv 'Scripts\pythonw.exe'
    if (-not (Test-Path $venvPythonw)) {
        Remove-Item $venv -Recurse -Force -ErrorAction SilentlyContinue
        Executar $python.Exe (@($python.Args) + @('-m', 'venv', $venv))
    }
    Executar $venvPython @('-m', 'pip', 'install', '--upgrade', 'pip', '--quiet', '--disable-pip-version-check')
    Executar $venvPython @('-m', 'pip', 'install', '--upgrade', '-r', (Join-Path $PastaInstalacao 'requirements.txt'),
                           '--quiet', '--disable-pip-version-check')
    Ok 'Dependencias instaladas'

    # A busca no Jusbrasil usa o Chrome instalado; sem ele, cai no Chromium do Playwright.
    # Baixar o Chromium garante que funcione nos dois casos (~150 MB, so na primeira vez).
    Etapa 'Baixando o navegador usado na busca do Jusbrasil (Chromium do Playwright)'
    Executar $venvPython @('-m', 'playwright', 'install', 'chromium')
    Ok 'Navegador pronto'

    $app = Join-Path $PastaInstalacao 'src\app_tk.py'
    Criar-Atalhos $venvPythonw "`"$app`""
    Registrar-Desinstalador

    Write-Host "`nPronto! Abra pelo atalho '$NomeAtalho' na Area de Trabalho." -ForegroundColor Green
    try {
        Start-Process $venvPythonw -ArgumentList "`"$app`"" -WorkingDirectory $PastaInstalacao
    }
    catch {
        # A instalacao terminou; so a abertura automatica falhou. Nao tratar como erro de instalacao.
        Write-Host "`nNao consegui abrir o programa automaticamente: $($_.Exception.Message)" -ForegroundColor Yellow
        if (E-BloqueioDePolitica $_) {
            Write-Host 'O Windows bloqueou o programa por uma politica de seguranca. Veja "Problemas comuns" no README.' -ForegroundColor Yellow
        }
    }
}
catch {
    Write-Host "`nERRO: $($_.Exception.Message)" -ForegroundColor Red
    if (E-BloqueioDePolitica $_) {
        Write-Host 'O Windows bloqueou um programa por uma politica de seguranca (Controle Inteligente de Aplicativos ou regra da empresa). Veja "Problemas comuns" no README.' -ForegroundColor Red
    } else {
        Write-Host 'Se o problema continuar, envie esta mensagem para o desenvolvedor.' -ForegroundColor Red
    }
    if ($PSScriptRoot) { exit 1 }   # via "irm | iex" nao fecha o terminal do usuario
}
finally {
    Restaurar-Preferencias
}
