# Автопостинг «Случайной улицы»

Автопостер планирует четыре фотопоста в календарный день. Минутный таймер systemd вызывает Python-процесс. При первом запуске за день процесс выбирает случайную минуту в каждом из четырёх интервалов по Москве и сохраняет её в SQLite.

| Слот | Время выхода, МСК |
| --- | --- |
| 1 | 12:00–12:44 |
| 2 | 13:15–13:59 |
| 3 | 18:00–19:14 |
| 4 | 19:45–20:59 |

Паузы между интервалами оставляют не менее 30 минут между соседними публикациями внутри каждого окна. Пропущенный интервал закрывается без отправки. Для проверки планового времени откройте журнал `random-street-view.service`.

## Откуда берутся фотографии

Бот использует два открытых каталога. В трёх четвертях попыток первым проверяется KartaView, в остальных — Panoramax. Если первый источник недоступен или не дал подходящего кадра, проверяется второй.

- **KartaView.** Бот запрашивает глобальную карту покрытия, разбивает области со снимками на крупные участки и выбирает случайный участок, маршрут и кадр рядом с ним. Участки вне двух последних постов идут первыми. Поиск ограничен четырьмя участками и двумя точками в каждом за одну попытку. Если KartaView отвечает кодом 429, поиск переключается на Panoramax. Фильтр принимает активные публичные снимки с маршрута, прошедшие обработку размытия, с именем автора и датой. [API поиска](https://kartaview.org/doc/photos), [карта покрытия](https://kartaview.org/doc/maptiles-coverage), [условия использования](https://kartaview.org/terms)
- **Panoramax.** Бот перемешивает проверенные области из [regions.json](regions.json), отдаёт приоритет областям вне двух последних постов, затем выбирает случайный кадр из ответа. Помимо европейских городов проверены Тайбэй и Фритаун. Сначала запрашивает случайную четверть области, затем при необходимости ищет по всей области. Для публикации нужны автор, дата, плоский JPEG, лицензия CC BY-SA 4.0 и соседний кадр в той же последовательности на расстоянии 3–150 метров. [API Panoramax](https://docs.panoramax.fr/backend/api/api/), [URL проигрывателя](https://docs.panoramax.fr/web-viewer/03_URL_settings/)

Один и тот же кадр не повторяется, а последовательность отдыхает семь календарных дней. История Panoramax совместима с новым отбором.

## Подписи

Дата, автор, источник и лицензия берутся из карточки снимка в API KartaView или Panoramax. Если в карточке есть корректное направление камеры, бот добавляет его по-английски. Photon получает только координаты выбранного кадра и возвращает топонимы OpenStreetMap на английском, когда они доступны. Если рядом есть именованная улица, её название добавляется в короткую строку контекста. Отдельная строка в подписи указывает авторство данных OpenStreetMap. [API Photon](https://github.com/komoot/photon/blob/master/docs/api-v1.md#reverse), [атрибуция OpenStreetMap](https://www.openstreetmap.org/copyright)

Бот делает до одного нового запроса к Photon на слот и сохраняет найденное место в SQLite. При сбое или отсутствии результата заголовком служит название области Panoramax или координаты KartaView. По умолчанию используется публичный сервер Photon для редких запросов. Задайте `STREET_VIEW_PHOTON_URL` с адресом другого совместимого `/reverse` или пустым значением, чтобы отключить геокодирование. [Условия использования демосервера Photon](https://github.com/komoot/photon#demo-server)

**Keep exploring** открывает исходный кадр и маршрут, **View on map** показывает точку съёмки. **Nearby on Google Street View** открывает панораму Google около координат кадра. Maps URL работает без ключа, но покрытие в таком случае не проверяется. Если задан `GOOGLE_STREET_VIEW_API_KEY`, бот делает запрос к Street View Metadata и показывает кнопку только при подтверждённой панораме. Фото в Telegram поступает из KartaView или Panoramax. Для Street View Static API нужен включённый биллинг. По глобальному прайсу у статических кадров есть лимит 10 000 бесплатных событий в месяц, а запросы метаданных тарифицируются отдельно с неограниченным бесплатным лимитом. Стандартные условия Google ограничивают экспорт и повторное размещение изображений за пределами сервисов. [Maps URLs](https://developers.google.com/maps/documentation/urls/get-started#displaying-a-street-view-panorama), [тарифы](https://developers.google.com/maps/billing-and-pricing/pricing), [условия Street View Static API](https://developers.google.com/maps/documentation/streetview/policies)

## Проверка и включение

Для локальной проверки нужны Python 3.12 и доступ к публичным API KartaView и Panoramax. Команда сохраняет JPG по новому пути и выводит подпись и кнопки в JSON. Telegram для предпросмотра не вызывается.

```sh
python3 -B poster.py preview --region madrid --output /tmp/street-preview.jpg
python3 -B poster.py preview --source kartaview --output /tmp/street-world-preview.jpg
python3.12 ci/check.py
```

Для сервера разместите `poster.py`, `street_sources.py`, `kartaview.py` и `regions.json` в `/opt/random-street-view`. Дайте отдельному боту право публиковать сообщения в новом канале. Подготовьте `/etc/random-street-view.env` по [шаблону](deploy/random-street-view.env.example) с доступом только для администратора сервера. Для проверки передайте защищённое окружение с токеном и публичным `@username` или числовым ID канала. Команда `python3 -B poster.py check-telegram` проверяет тип чата и право бота публиковать, затем выводит подтверждённый ID. Запишите этот числовой ID в конфигурацию сервиса. [Telegram Bot API](https://core.telegram.org/bots/api#getchatmember)

После проверки точной цели разместите [service](deploy/random-street-view.service) и [timer](deploy/random-street-view.timer) в `/etc/systemd/system`. Активируйте таймер только для канала, в котором уже можно публиковать. В первый проход сразу может выпасть текущая минута.

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now random-street-view.timer
systemctl list-timers random-street-view.timer
sudo journalctl -u random-street-view.service -n 40 --no-pager
```

### Разовый стартовый пост

После деплоя проверенного релиза создайте флаг `/run/random-street-view.launch` и запустите штатный сервис.

```sh
sudo install -o root -g root -m 0644 /dev/null /run/random-street-view.launch
sudo systemctl start random-street-view.service
sudo journalctl -u random-street-view.service -n 20 --no-pager
```

Стартовый пост может выйти за пределами расписания. В открытом интервале он занимает место ожидающего планового поста. Сервис записывает стартовый слот в SQLite один раз для канала и сохраняет результат доставки. Запись `Published … (slot 0) as Telegram message …` подтверждает отправку. После проверки записи удалите флаг командой `sudo rm -f /run/random-street-view.launch`. При временной ошибке штатный таймер продолжит попытки до полуночи. При неопределённом результате сверяйте пост с каналом.

## Разработка и деплой

Создайте ветку от свежего `origin/main`, запустите `python3.12 ci/check.py` и откройте PR. Проверка компилирует Python-файлы, читает список регионов штатным загрузчиком и запускает unittest без внешней сети и токенов. Ревью и обсуждение проходят во вкладке **Files changed**. Сливать PR можно после прохождения проверки **Python 3.12** и закрытия обсуждений. Отчёт покрытия доступен в сводке CI и артефакте `coverage-python-3.12`.

После merge GitHub Actions повторяет проверку для нового коммита `main` и публикует его SHA в ветке `ci-verified`. Отдельный таймер на сервере раз в минуту проверяет обе ветки и устанавливает релиз, только если они указывают на один коммит. Следующий вызов таймера публикации использует этот релиз. Файл окружения, база SQLite и расписание остаются общими для всех релизов. GitHub Actions не получает доступ к серверу или токену Telegram.

Для первого включения разместите компоненты обновления из проверенной копии репозитория. Эти команды рассчитаны на сервер, где [уже настроен](#проверка-и-включение) основной таймер публикации.

```sh
sudo install -o root -g root -m 0644 deploy/update_release.py /usr/local/sbin/random-street-view-deploy.py
sudo install -o root -g root -m 0644 deploy/random-street-view-deploy.service deploy/random-street-view-deploy.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now random-street-view-deploy.timer
systemctl list-timers random-street-view-deploy.timer
sudo journalctl -u random-street-view-deploy.service -n 40 --no-pager
systemctl show -p WorkingDirectory random-street-view.service
```

Файлы релиза хранятся в `/opt/random-street-view/releases/<SHA>/`. Автоматически обновляются только файлы приложения. Для изменения установленных unit-файлов и обновляющего скрипта повторите установку вручную. Чтобы отложить обновления, остановите таймер деплоя и его service. Для отката к первоначальной установке удалите `/etc/systemd/system/random-street-view.service.d/10-release.conf` и выполните `sudo systemctl daemon-reload`. Для отката к другому сохранённому релизу укажите его каталог в `WorkingDirectory` и абсолютный путь к его `poster.py` в `ExecStart` того же файла.

## Восстановление

SQLite хранится в `/var/lib/random-street-view`. Один экземпляр обработчика работает под файловой блокировкой. Если источник недоступен или нет подходящего снимка, новая попытка назначается через десять минут в пределах интервала слота. При ответе Telegram 429 пауза `retry_after` сохраняется для всего канала и действует на следующие слоты. Таймаут, неизвестный результат Telegram или прерванная отправка переводят слот в `uncertain`. Сверьте результат в канале перед ручной отправкой. Явное отклонение Telegram другим кодом 4xx завершает слот с ошибкой. История прежнего ежедневного расписания также учитывается при проверке повторов кадров и маршрутов.

Чтобы остановить автоматическую публикацию, выполните `sudo systemctl disable --now random-street-view.timer`. Уже запущенный процесс можно проверить через `systemctl status random-street-view.service`.
