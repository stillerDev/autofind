# AutoFind vs Kensaku — 100 miss latency probes

Date: 2026-12-07 01:17:28. Kensaku source SHA: 9619248b8edb8a083c074f57657736693258c724. AutoFind source SHA: fd1d606dc969f524a140321f9466326f10fd5342; machine: DESKTOP-368 (Windows-11-10.0.26200-SP0); dataset: synthetic-10001-full.

Method: 7 measured HTTP round trips per engine per probe (miss cache mode), median in milliseconds, limit 12. Same corpus and same query string for both engines.
Result: AutoFind won 86/100, Kensaku 14/100; median advantage 2.7x.

## Query groups (median HTTP round trip)

| Group | Queries | AutoFind (ms) | Kensaku (ms) | Wins AutoFind/Kensaku |
|---|---:|---:|---:|---:|
| Latin terms | 25 | 3.03 | 9.17 | 25/0 |
| Cyrillic terms | 20 | 3.09 | 8.15 | 19/1 |
| Phrases | 20 | 3.75 | 8.26 | 19/1 |
| Query operators | 15 | 6.51 | 3.97 | 3/12 |
| Mixed and edge cases | 20 | 3.13 | 7.77 | 20/0 |

| Тест | AutoFind (мс) | Kensaku (мс) | Победитель и на сколько |
|---|---:|---:|---|
| 001. auth | 2.88 | 7.17 | AutoFind 2.5× |
| 002. config | 3.38 | 7.23 | AutoFind 2.1× |
| 003. invoice | 3.11 | 7.54 | AutoFind 2.4× |
| 004. report | 2.64 | 31.28 | AutoFind 11.9× |
| 005. readme | 4.17 | 7.65 | AutoFind 1.8× |
| 006. python | 3.14 | 18.57 | AutoFind 5.9× |
| 007. javascript | 2.87 | 30.95 | AutoFind 10.8× |
| 008. sqlite | 3.24 | 8.60 | AutoFind 2.7× |
| 009. browser | 3.23 | 26.48 | AutoFind 8.2× |
| 010. windows | 2.63 | 22.51 | AutoFind 8.5× |
| 011. linux | 2.91 | 8.17 | AutoFind 2.8× |
| 012. docker | 4.00 | 8.38 | AutoFind 2.1× |
| 013. github | 3.17 | 10.66 | AutoFind 3.4× |
| 014. october | 3.09 | 23.48 | AutoFind 7.6× |
| 015. summary | 3.03 | 8.70 | AutoFind 2.9× |
| 016. budget | 3.13 | 8.64 | AutoFind 2.8× |
| 017. contract | 3.05 | 8.56 | AutoFind 2.8× |
| 018. design | 3.69 | 16.22 | AutoFind 4.4× |
| 019. image | 2.73 | 16.33 | AutoFind 6.0× |
| 020. screenshot | 2.86 | 8.20 | AutoFind 2.9× |
| 021. search | 2.48 | 9.90 | AutoFind 4.0× |
| 022. index | 2.57 | 9.17 | AutoFind 3.6× |
| 023. watcher | 2.92 | 7.17 | AutoFind 2.5× |
| 024. vector | 3.01 | 18.07 | AutoFind 6.0× |
| 025. benchmark | 2.68 | 17.46 | AutoFind 6.5× |
| 026. авторизация | 3.09 | 6.49 | AutoFind 2.1× |
| 027. бюджет | 2.11 | 8.63 | AutoFind 4.1× |
| 028. проект | 3.62 | 16.91 | AutoFind 4.7× |
| 029. пароль | 3.29 | 18.17 | AutoFind 5.5× |
| 030. скриншот | 2.53 | 7.51 | AutoFind 3.0× |
| 031. договор | 2.09 | 7.67 | AutoFind 3.7× |
| 032. смета | 3.26 | 22.05 | AutoFind 6.8× |
| 033. март | 3.07 | 6.90 | AutoFind 2.2× |
| 034. отчет | 2.45 | 6.91 | AutoFind 2.8× |
| 035. аналитика | 3.12 | 9.50 | AutoFind 3.0× |
| 036. база данных | 3.67 | 7.25 | AutoFind 2.0× |
| 037. поиск | 2.77 | 26.26 | AutoFind 9.5× |
| 038. индекс | 2.36 | 10.30 | AutoFind 4.4× |
| 039. архив | 3.36 | 7.06 | AutoFind 2.1× |
| 040. документ | 19.63 | 24.13 | AutoFind 1.2× |
| 041. таблица | 9.47 | 6.99 | Kensaku 1.4× |
| 042. заполнить | 3.09 | 18.41 | AutoFind 5.9× |
| 043. ошибка | 3.06 | 7.07 | AutoFind 2.3× |
| 044. доступ | 3.25 | 7.36 | AutoFind 2.3× |
| 045. настройки | 2.95 | 16.01 | AutoFind 5.4× |
| 046. def search | 2.80 | 17.46 | AutoFind 6.2× |
| 047. class User | 4.45 | 6.58 | AutoFind 1.5× |
| 048. import sqlite3 | 3.67 | 9.17 | AutoFind 2.5× |
| 049. JSON API | 4.39 | 7.21 | AutoFind 1.6× |
| 050. REST endpoint | 5.13 | 8.69 | AutoFind 1.7× |
| 051. report 2026 | 4.36 | 17.68 | AutoFind 4.1× |
| 052. test run | 2.01 | 8.90 | AutoFind 4.4× |
| 053. code review | 5.85 | 9.85 | AutoFind 1.7× |
| 054. unit test | 3.80 | 8.07 | AutoFind 2.1× |
| 055. token auth | 4.82 | 6.56 | AutoFind 1.4× |
| 056. user profile | 5.78 | 8.39 | AutoFind 1.5× |
| 057. data export | 3.29 | 17.74 | AutoFind 5.4× |
| 058. file index | 6.94 | 6.61 | Kensaku 1.0× |
| 059. OCR text | 3.58 | 7.00 | AutoFind 2.0× |
| 060. semantic search | 3.44 | 7.70 | AutoFind 2.2× |
| 061. quick filter | 3.04 | 8.27 | AutoFind 2.7× |
| 062. dark theme | 4.24 | 9.93 | AutoFind 2.3× |
| 063. window mode | 3.41 | 8.19 | AutoFind 2.4× |
| 064. hotkey change | 3.71 | 8.25 | AutoFind 2.2× |
| 065. release notes | 2.93 | 7.42 | AutoFind 2.5× |
| 066. ext:py | 10.05 | 3.97 | Kensaku 2.5× |
| 067. ext:md | 9.45 | 5.11 | Kensaku 1.8× |
| 068. ext:json | 10.26 | 4.69 | Kensaku 2.2× |
| 069. ext:txt | 11.08 | 5.28 | Kensaku 2.1× |
| 070. ext:png | 6.24 | 14.04 | AutoFind 2.3× |
| 071. ext:rs | 6.64 | 1.11 | Kensaku 6.0× |
| 072. ext:html | 6.51 | 0.89 | Kensaku 7.3× |
| 073. ext:exe | 6.68 | 14.48 | AutoFind 2.2× |
| 074. path:Downloads | 6.08 | 2.14 | Kensaku 2.8× |
| 075. path:Documents | 5.41 | 1.85 | Kensaku 2.9× |
| 076. path:Desktop | 5.63 | 15.17 | AutoFind 2.7× |
| 077. since:7d | 3.22 | 0.83 | Kensaku 3.9× |
| 078. since:30d | 3.38 | 1.15 | Kensaku 2.9× |
| 079. since:1h | 3.41 | 0.91 | Kensaku 3.7× |
| 080. sort:name | 23.13 | 15.41 | Kensaku 1.5× |
| 081. static-e5 | 3.54 | 7.12 | AutoFind 2.0× |
| 082. numpy | 3.11 | 6.75 | AutoFind 2.2× |
| 083. kensaku | 2.87 | 16.30 | AutoFind 5.7× |
| 084. autofind | 3.01 | 7.39 | AutoFind 2.5× |
| 085. 2026 | 1.96 | 8.19 | AutoFind 4.2× |
| 086. 12345 | 3.52 | 7.02 | AutoFind 2.0× |
| 087. API v2 | 3.15 | 21.52 | AutoFind 6.8× |
| 088. TODO | 3.50 | 6.66 | AutoFind 1.9× |
| 089. FIXME | 3.25 | 7.88 | AutoFind 2.4× |
| 090. WIP | 3.50 | 6.96 | AutoFind 2.0× |
| 091. 中文数据 | 3.26 | 7.71 | AutoFind 2.4× |
| 092. 日本語 | 3.30 | 7.43 | AutoFind 2.3× |
| 093. UPPERCASE | 3.77 | 7.83 | AutoFind 2.1× |
| 094. mixedCase | 2.96 | 7.85 | AutoFind 2.7× |
| 095. a.b.c | 2.84 | 15.59 | AutoFind 5.5× |
| 096. C:\Users | 3.02 | 30.40 | AutoFind 10.1× |
| 097. ~temp~ | 3.00 | 8.58 | AutoFind 2.9× |
| 098. file_name_2026 | 2.66 | 6.65 | AutoFind 2.5× |
| 099. long phrase with many words | 2.70 | 19.08 | AutoFind 7.1× |
| 100. xor | 3.36 | 6.94 | AutoFind 2.1× |
