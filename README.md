# Labo STM32 : programmation à distance d'une carte STM32 par le cloud

Plateforme auto-hébergée qui permet de programmer une vraie carte STM32 depuis un navigateur, sans câble ni logiciel côté utilisateur. L'utilisateur dépose un fichier `.bin` sur une page web. Une passerelle ESP32 le récupère par Wi-Fi, l'écrit dans la flash de la STM32 via son bootloader UART, vérifie chaque octet, puis renvoie en direct ce que le programme affiche sur sa liaison série.

- **Application industrielle :** mise à jour de firmware à distance (OTA) d'un microcontrôleur qui n'a pas de connexion réseau, avec retour arrière automatique en cas d'échec.
- **Démonstrateur :** laboratoire à distance pour les étudiants de l'ENISo.

![Interface web](docs/img/interface.png)

## Fonctions

| Fonction | Description | État |
|---|---|---|
| Programmation à distance | Dépôt d'un `.bin` depuis la page, écriture par le bootloader de la STM32 (AN3155) | ✅ testée sur carte |
| Intégrité | SHA-256 du fichier vérifié avant écriture, puis relecture complète de la flash | ✅ testée sur carte |
| Suivi en direct | Étapes (téléchargement, effacement, écriture, vérification, exécution) et sortie série affichées ligne par ligne | ✅ testée sur carte |
| Retour arrière automatique | Si l'écriture échoue, la passerelle réinstalle et vérifie le dernier programme valide | ✅ testée par injection de défaut |
| Mise à jour à distance de la passerelle | L'administrateur dépose un nouveau programme ESP32 ; la passerelle l'installe seule, sans câble | ✅ testée (1.0 → 1.1) |
| État de la carte | En ligne, occupée ou hors ligne, à partir des signes de vie de la passerelle | ✅ |
| Comptes | Étudiants et administrateurs, gestion depuis la page, export CSV | ✅ |

## Architecture

![Architecture](docs/img/architecture.png)

| Bloc | Rôle | Technologies |
|---|---|---|
| Serveur cloud | Page web, API, comptes, file de travaux, fichiers | AWS EC2 (t3.micro, Ubuntu Server 26.04 LTS), Docker Compose |
| Reverse proxy | HTTPS automatique, sert la page web | Caddy + Let's Encrypt |
| API | Comptes, travaux, suivi en direct, versions de la passerelle | Python, FastAPI, SQLite |
| Passerelle | Interroge le serveur, programme la STM32, renvoie la sortie, se met à jour | ESP32 (Arduino), Wi-Fi, LittleFS, SHA-256, Update (OTA) |
| Cible | Exécute le programme de l'utilisateur | STM32F103 (Blue Pill), bootloader système |

C'est toujours l'ESP32 qui contacte le serveur (toutes les 5 s). Aucun port n'est à ouvrir côté carte : elle fonctionne derrière n'importe quel Wi-Fi, y compris un partage de connexion.

## Fonctionnement d'un travail

1. L'utilisateur dépose un fichier `.bin` (256 Ko maximum) ; le serveur calcule son SHA-256.
2. L'ESP32 récupère le travail, télécharge le fichier et vérifie son empreinte.
3. Il met la STM32 en mode bootloader (BOOT0 = 1, puis reset), efface la flash, écrit le programme et le relit octet par octet.
4. La STM32 redémarre sur le programme ; sa sortie série est transmise au serveur chaque seconde, jusqu'à `FIN` ou 30 s.
5. En cas d'échec d'écriture ou de vérification, le dernier programme valide est réinstallé automatiquement.

Mesure : environ 3 s pour télécharger, écrire et vérifier un programme de 10 Ko.

![Retour arrière](docs/img/retour-arriere.png)

*Retour arrière : coupure simulée pendant l'écriture, puis réinstallation et vérification de l'ancien programme.*

## Matériel et câblage

![Schéma de câblage](docs/img/cablage.png)

| ESP32 (inscription) | Blue Pill | Rôle |
|---|---|---|
| TX2 (GPIO 17) | A10 (RX1) | Données vers la STM32 |
| RX2 (GPIO 16) | A9 (TX1) | Données depuis la STM32 |
| D18 | BOOT0, broche du milieu (cavalier retiré) | Choix du mode bootloader |
| D19 | R (NRST) | Reset |
| GND | G | Masse commune |

Chaque carte est alimentée par son propre câble USB ; le cavalier BOOT1 reste sur 0.

![Montage réel](docs/img/montage.jpg)

## Organisation du dépôt

```
stm32-remote-flash/
├── cloud/                    # Serveur (déployé sur AWS)
│   ├── docker-compose.yml    # Caddy + Portainer + API
│   ├── Caddyfile             # HTTPS et routage
│   ├── .env.example          # Modèle de configuration (AGENT_KEY)
│   ├── api/                  # API FastAPI (main.py, manage.py, Dockerfile)
│   └── web/                  # Page web (index.html, img/)
├── firmware/
│   ├── esp32-gateway/        # Passerelle ESP32 et croquis de test
│   └── stm32-tests/          # Programmes de test STM32CubeIDE (led_test, compteur)
└── docs/img/                 # Images du README
```

## Installation

### Serveur

Sur une machine Ubuntu avec Docker :

```bash
git clone https://github.com/OnsJablaoui/stm32-remote-flash.git
cd stm32-remote-flash/cloud
echo "AGENT_KEY=$(openssl rand -hex 24)" > .env
# Adapter le nom de domaine dans le Caddyfile
docker compose up -d --build
docker compose exec api python manage.py ajouter admin --admin
```

Les autres comptes se créent ensuite depuis le module **Comptes** de la page. Le pare-feu doit laisser les ports 80 et 443 ouverts à tous : la passerelle utilise le port 80.

### Passerelle ESP32

1. Ouvrir `firmware/esp32-gateway/esp32_gateway/esp32_gateway.ino` dans Arduino IDE (cœur esp32, carte « ESP32 Dev Module »).
2. Créer à côté un fichier `secrets.h`, jamais versionné :
   ```cpp
   #define WIFI_SSID_1 "..."
   #define WIFI_PASS_1 "..."
   #define WIFI_SSID_2 "..."
   #define WIFI_PASS_2 "..."
   #define API_URL     "http://<adresse-du-serveur>/api"
   #define AGENT_KEY   "<même valeur que dans .env>"
   ```
3. Téléverser une première fois par USB. Les versions suivantes peuvent être déposées depuis le module **Maintenance de la passerelle** : augmenter `VERSION_PASSERELLE`, puis *Croquis → Exporter les binaires compilés* et déposer `esp32_gateway.ino.bin`.

### Programmes STM32

Dans STM32CubeIDE, activer **Properties → C/C++ Build → Settings → MCU Post build outputs → Convert to binary file**. Pour que `printf` sorte sur l'USART1 (115200 bauds, 8N1) :

```c
int __io_putchar(int ch) {
  HAL_UART_Transmit(&huart1, (uint8_t *)&ch, 1, HAL_MAX_DELAY);
  return ch;
}
```

Terminer la sortie par `printf("FIN\r\n");` pour que le résultat revienne sans attendre les 30 s.

## Sécurité

- SSH par clé uniquement ; ports 22 et 9443 limités à l'adresse de l'administratrice.
- HTTPS pour les utilisateurs ; mots de passe hachés (PBKDF2-SHA256, 200 000 itérations, sel) ; session `HttpOnly`, `Secure`, `SameSite=Strict`.
- Passerelle authentifiée par une clé partagée (en-tête `X-Agent-Key`, comparaison en temps constant).
- Mise à jour de la passerelle réservée à l'administrateur, fichier ESP32 contrôlé, SHA-256 vérifié avant activation.
- Aucun secret dans le dépôt : `.env`, `secrets.h`, `*.pem` et les dossiers `build` sont exclus par `.gitignore`.

## Limites et perspectives

- La passerelle communique encore en HTTP : passer en HTTPS et **signer** les firmwares (authenticité, en plus de l'intégrité).
- Une seule carte : répartir les travaux entre plusieurs passerelles.
- Détecter un programme qui démarre mais se bloque, pour déclencher aussi le retour arrière.
- Sauvegardes automatiques de la base de données.

## Références

- ST AN3155 : protocole USART du bootloader STM32
- ST AN2606 : modes de démarrage du bootloader système STM32

## Auteur

Ons Jablaoui, élève ingénieure en électronique industrielle, ENISo (École Nationale d'Ingénieurs de Sousse). Projet semestriel, 2026.
