# Регистрирует в Планировщике заданий Windows задачу "prime-replay".
#
#   powershell -ExecutionPolicy Bypass -File schedule\register-task.ps1                 # раз в сутки в 09:00
#   powershell -ExecutionPolicy Bypass -File schedule\register-task.ps1 -EveryMinutes 1 # раз в минуту (демонстрация)
#
# Удалить задачу: Unregister-ScheduledTask -TaskName prime-replay -Confirm:$false

param(
    [int]$EveryMinutes = 0,
    [string]$At = "09:00"
)

$root = Split-Path -Parent $PSScriptRoot 
# Планировщик не знает вашего PATH: путь к uv пишем полностью.
$uv = (Get-Command uv -ErrorAction Stop).Source
New-Item -ItemType Directory -Force -Path (Join-Path $root "logs") | Out-Null #Создание директории логов

# Всё, что упало до открытия журнала программы (не найден uv, нет .env), попадёт в logs\scheduler.log.
# PYTHONIOENCODING: при выводе в файл Python иначе пишет в кодировке консоли, и русский текст в логе ломается.
$command = "/c cd /d `"$root`" && set `"PYTHONIOENCODING=utf-8`" && `"$uv`" run prime replay >> logs\scheduler.log 2>&1"
#cоздание действия планировщика
$action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument $command -WorkingDirectory $root

if ($EveryMinutes -gt 0) {
    $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
        -RepetitionInterval (New-TimeSpan -Minutes $EveryMinutes)
} else {
    $trigger = New-ScheduledTaskTrigger -Daily -At $At
}

# StartWhenAvailable: если компьютер был выключен в момент запуска, задача выполнится после включения.
# MultipleInstances IgnoreNew: новый запуск не стартует, пока не закончился предыдущий.
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew ` #MultipleInstances IgnoreNew	Не запускать второй экземпляр задачи одновременно
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10)

#Регистрация задачи в Windows
Register-ScheduledTask -TaskName "prime-replay" -Action $action -Trigger $trigger -Settings $settings `
    -Description "ПРАЙМ: replay следующего дня учебной истории" -Force | Out-Null

Write-Host "Задача prime-replay зарегистрирована. Проверить: Get-ScheduledTaskInfo -TaskName prime-replay"
