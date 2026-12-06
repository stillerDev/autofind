# AutoFind vs Kensaku — 100 warm latency probes

Date: 2026-12-07 01:17:16. Kensaku source SHA: 9619248b8edb8a083c074f57657736693258c724. AutoFind source SHA: fd1d606dc969f524a140321f9466326f10fd5342; machine: DESKTOP-368 (Windows-11-10.0.26200-SP0); dataset: synthetic-10001-full.

Method: 7 measured HTTP round trips per engine per probe (warm cache mode), median in milliseconds, limit 12. Same corpus and same query string for both engines.
Result: AutoFind won 100/100, Kensaku 0/100; median advantage 33.7x.

## Query groups (median HTTP round trip)

| Group | Queries | AutoFind (ms) | Kensaku (ms) | Wins AutoFind/Kensaku |
|---|---:|---:|---:|---:|
| Latin terms | 25 | 0.28 | 9.56 | 25/0 |
| Cyrillic terms | 20 | 0.27 | 7.82 | 20/0 |
| Phrases | 20 | 0.23 | 8.05 | 20/0 |
| Query operators | 15 | 0.28 | 4.23 | 15/0 |
| Mixed and edge cases | 20 | 0.28 | 8.41 | 20/0 |

| Тест | AutoFind (мс) | Kensaku (мс) | Победитель и на сколько |
|---|---:|---:|---|
| 001. auth | 0.19 | 6.58 | AutoFind 34.7× |
| 002. config | 0.29 | 23.42 | AutoFind 80.9× |
| 003. invoice | 0.26 | 30.62 | AutoFind 118.0× |
| 004. report | 0.31 | 7.90 | AutoFind 25.5× |
| 005. readme | 0.28 | 8.44 | AutoFind 30.2× |
| 006. python | 0.31 | 16.19 | AutoFind 52.3× |
| 007. javascript | 0.18 | 7.00 | AutoFind 39.4× |
| 008. sqlite | 0.16 | 6.64 | AutoFind 40.3× |
| 009. browser | 0.29 | 7.76 | AutoFind 27.0× |
| 010. windows | 0.30 | 9.91 | AutoFind 32.7× |
| 011. linux | 0.27 | 10.24 | AutoFind 37.8× |
| 012. docker | 0.28 | 8.39 | AutoFind 30.3× |
| 013. github | 0.31 | 31.55 | AutoFind 101.2× |
| 014. october | 0.24 | 7.23 | AutoFind 30.1× |
| 015. summary | 0.28 | 6.66 | AutoFind 23.7× |
| 016. budget | 0.32 | 24.51 | AutoFind 76.9× |
| 017. contract | 0.19 | 23.81 | AutoFind 124.9× |
| 018. design | 0.29 | 23.40 | AutoFind 79.7× |
| 019. image | 0.30 | 23.55 | AutoFind 79.4× |
| 020. screenshot | 0.27 | 23.25 | AutoFind 86.1× |
| 021. search | 0.28 | 9.56 | AutoFind 33.8× |
| 022. index | 0.35 | 9.52 | AutoFind 26.9× |
| 023. watcher | 0.16 | 7.86 | AutoFind 47.7× |
| 024. vector | 0.26 | 7.36 | AutoFind 28.2× |
| 025. benchmark | 0.23 | 22.92 | AutoFind 98.8× |
| 026. авторизация | 0.28 | 30.18 | AutoFind 109.2× |
| 027. бюджет | 0.19 | 8.52 | AutoFind 46.0× |
| 028. проект | 0.31 | 9.66 | AutoFind 31.4× |
| 029. пароль | 0.26 | 7.58 | AutoFind 29.0× |
| 030. скриншот | 0.28 | 23.88 | AutoFind 85.4× |
| 031. договор | 0.20 | 19.00 | AutoFind 97.3× |
| 032. смета | 0.27 | 7.15 | AutoFind 26.7× |
| 033. март | 0.17 | 7.33 | AutoFind 42.1× |
| 034. отчет | 0.34 | 7.73 | AutoFind 22.8× |
| 035. аналитика | 0.33 | 6.59 | AutoFind 20.2× |
| 036. база данных | 0.32 | 7.01 | AutoFind 21.7× |
| 037. поиск | 0.29 | 25.14 | AutoFind 85.4× |
| 038. индекс | 0.34 | 7.90 | AutoFind 23.3× |
| 039. архив | 0.26 | 6.92 | AutoFind 26.8× |
| 040. документ | 0.18 | 7.92 | AutoFind 43.0× |
| 041. таблица | 0.22 | 7.29 | AutoFind 33.9× |
| 042. заполнить | 0.25 | 7.41 | AutoFind 30.0× |
| 043. ошибка | 0.22 | 28.77 | AutoFind 127.9× |
| 044. доступ | 0.20 | 8.85 | AutoFind 43.9× |
| 045. настройки | 0.43 | 7.21 | AutoFind 16.7× |
| 046. def search | 0.21 | 15.93 | AutoFind 74.4× |
| 047. class User | 0.29 | 6.58 | AutoFind 22.6× |
| 048. import sqlite3 | 0.17 | 8.05 | AutoFind 47.9× |
| 049. JSON API | 0.20 | 8.04 | AutoFind 39.4× |
| 050. REST endpoint | 0.31 | 7.43 | AutoFind 23.9× |
| 051. report 2026 | 0.32 | 8.71 | AutoFind 27.0× |
| 052. test run | 0.26 | 6.48 | AutoFind 25.3× |
| 053. code review | 0.34 | 19.99 | AutoFind 58.7× |
| 054. unit test | 0.18 | 29.82 | AutoFind 168.1× |
| 055. token auth | 0.22 | 7.39 | AutoFind 33.7× |
| 056. user profile | 0.31 | 8.45 | AutoFind 27.5× |
| 057. data export | 0.35 | 6.45 | AutoFind 18.6× |
| 058. file index | 0.25 | 7.10 | AutoFind 28.2× |
| 059. OCR text | 0.23 | 7.31 | AutoFind 32.3× |
| 060. semantic search | 0.26 | 8.06 | AutoFind 30.6× |
| 061. quick filter | 0.23 | 11.12 | AutoFind 47.5× |
| 062. dark theme | 0.23 | 20.58 | AutoFind 88.4× |
| 063. window mode | 0.18 | 6.95 | AutoFind 37.9× |
| 064. hotkey change | 0.20 | 8.56 | AutoFind 42.5× |
| 065. release notes | 0.20 | 21.28 | AutoFind 105.2× |
| 066. ext:py | 0.31 | 6.09 | AutoFind 19.8× |
| 067. ext:md | 0.31 | 5.57 | AutoFind 18.2× |
| 068. ext:json | 0.29 | 6.34 | AutoFind 22.1× |
| 069. ext:txt | 0.20 | 4.23 | AutoFind 21.5× |
| 070. ext:png | 0.36 | 0.79 | AutoFind 2.2× |
| 071. ext:rs | 0.23 | 14.72 | AutoFind 63.1× |
| 072. ext:html | 0.29 | 0.71 | AutoFind 2.5× |
| 073. ext:exe | 0.23 | 15.44 | AutoFind 66.3× |
| 074. path:Downloads | 0.29 | 1.28 | AutoFind 4.5× |
| 075. path:Documents | 0.29 | 15.04 | AutoFind 51.8× |
| 076. path:Desktop | 0.28 | 12.78 | AutoFind 45.9× |
| 077. since:7d | 0.25 | 0.80 | AutoFind 3.2× |
| 078. since:30d | 0.18 | 0.93 | AutoFind 5.3× |
| 079. since:1h | 0.25 | 0.74 | AutoFind 2.9× |
| 080. sort:name | 0.28 | 2.51 | AutoFind 9.1× |
| 081. static-e5 | 0.32 | 28.44 | AutoFind 89.4× |
| 082. numpy | 0.33 | 8.27 | AutoFind 25.3× |
| 083. kensaku | 0.34 | 7.12 | AutoFind 21.2× |
| 084. autofind | 0.30 | 8.55 | AutoFind 28.1× |
| 085. 2026 | 0.28 | 8.92 | AutoFind 32.2× |
| 086. 12345 | 0.32 | 23.81 | AutoFind 73.5× |
| 087. API v2 | 0.33 | 6.65 | AutoFind 20.4× |
| 088. TODO | 0.26 | 8.61 | AutoFind 33.6× |
| 089. FIXME | 0.20 | 7.75 | AutoFind 37.9× |
| 090. WIP | 0.20 | 6.92 | AutoFind 34.9× |
| 091. 中文数据 | 0.31 | 7.33 | AutoFind 23.3× |
| 092. 日本語 | 0.25 | 7.76 | AutoFind 30.9× |
| 093. UPPERCASE | 0.27 | 7.29 | AutoFind 27.3× |
| 094. mixedCase | 0.28 | 17.39 | AutoFind 62.5× |
| 095. a.b.c | 0.30 | 7.38 | AutoFind 24.6× |
| 096. C:\Users | 0.23 | 28.82 | AutoFind 123.2× |
| 097. ~temp~ | 0.24 | 10.70 | AutoFind 44.7× |
| 098. file_name_2026 | 0.23 | 29.99 | AutoFind 131.8× |
| 099. long phrase with many words | 0.29 | 9.33 | AutoFind 32.5× |
| 100. xor | 0.17 | 7.78 | AutoFind 44.6× |
