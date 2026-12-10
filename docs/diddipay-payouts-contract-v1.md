# DiddiPay - contrat Payouts v1

Ce document s'adresse aux autres modules (DiddiGo, DiddiSend, DiddiFood, et tout futur
module) qui doivent verser de l'argent a un tiers (restaurant, chauffeur, coursier, etc.)
via le coeur PaymentIntent de DiddiPay. Il decrit le contrat stable que ces modules doivent
respecter - rien ici ne depend du prestataire (PSP) que DiddiPay utilise reellement en
coulisse, et c'est deliberement le cas (voir "Agnostique au rail" ci-dessous).

Ce contrat est distinct du retrait du wallet historique (`/payfund/v1/wallet/withdraw`,
voir `DiddiPay_Contrat_API.md` §13) : deux chemins separes, ne pas les confondre.

## Authentification

Identique au reste du coeur PaymentIntent (`DiddiPay_Contrat_API.md` §2) :

```http
Authorization: Bearer <DiddiFreeID service token>
X-Client-ID: <client id>
```

Audience `diddipay`, scopes `diddipay:payouts:write` (creation) et
`diddipay:payouts:read` (consultation).

## Creer un payout

```http
POST /payfund/v1/payouts
Idempotency-Key: <cle stable par versement>
```

```json
{
  "business_reference": "diddifood:order:order-42:restaurant-payout:v1",
  "processor": "pawapay",
  "beneficiary_reference": "restaurant:rest-7",
  "beneficiary_destination": {
    "type": "mobile_money",
    "phone": "+2250700000789",
    "network": "mtn"
  },
  "amount": 4500,
  "currency": "XOF",
  "metadata": {},
  "expected_fee": 100
}
```

- `amount` : montant **brut** retire au module. Le beneficiaire recoit `amount - fee`
  (voir « Frais »).
- `expected_fee` (optionnel) : les frais montres a l'utilisateur (`GET /payouts/fee-quote`).
  Si les frais ont change depuis : `409 PAYOUT_FEE_CHANGED`, rien n'est envoye.
- `beneficiary_reference` : identifiant metier opaque, defini et interprete uniquement par
  le module appelant (ex. un UUID de restaurant). DiddiPay ne l'interprete jamais.
- `beneficiary_destination` : **ou va l'argent**. Voir section suivante - c'est la partie
  agnostique au rail.
- `Idempotency-Key` + le corps de la requete forment une empreinte : un replay identique
  renvoie le meme payout (`200`), un replay avec un corps different renvoie
  `409 IDEMPOTENCY_CONFLICT`.

Reponse `201` :

```json
{
  "id": "...",
  "client_id": "diddifood",
  "business_reference": "...",
  "beneficiary_reference": "restaurant:rest-7",
  "beneficiary_destination": {"type": "mobile_money", "phone": "+2250700000789", "network": "mtn"},
  "amount": 4500,
  "fee": 100,
  "net_amount": 4400,
  "currency": "XOF",
  "status": "processing",
  "processor": "pawapay",
  "provider_status": "accepted",
  "failure_code": null,
  "metadata": {},
  "created_at": "...",
  "updated_at": "..."
}
```

`processor` est optionnel dans la requete. S'il est absent, DiddiPay utilise strictement
`PAYMENT_PROCESSOR_MODE`. S'il est present, il devient le processeur explicite de ce payout.
La valeur retournee est le processeur effectivement utilisee et est utile pour l'audit ; les
modules ne doivent pas construire leur logique metier autour d'un nom de PSP.

## `beneficiary_destination` - agnostique au rail

C'est le coeur du contrat : `beneficiary_destination` est un objet avec un champ `type`
discriminant. Un seul type existe aujourd'hui :

```json
{"type": "mobile_money", "phone": "+2250700000789", "network": "mtn"}
```

`network` est une chaine libre (`mtn`, `orange`, `moov`, ...). DiddiPay la valide contre les
capacites du processeur deja choisi ; elle ne declenche jamais un changement automatique de PSP.

**Ce qui est garanti rester stable :**

- La forme `{"type": ..., ...champs propres au type}` ne change pas quand DiddiPay change
  de PSP en interne, en ajoute un second, ou retire un PSP existant.
- Un nouveau type de destination (ex. `bank_transfer` plus tard) s'ajoutera comme une
  nouvelle variante du meme champ - **aucun module appelant existant n'aura besoin de
  changer son code** pour un type qu'il n'utilise pas.
- Les modules ne doivent jamais coder en dur un nom de PSP (`pawapay`, `paystack`, etc.)
  nulle part dans leur logique d'appel. Si un jour un module a besoin de savoir si un rail
  particulier est disponible, ce sera via une capacite exposee par DiddiPay (a definir si
  le besoin se presente), pas en inspectant `processor`.

**Pourquoi ce choix** : le module appelant choisit au besoin un processeur explicite ; sinon la
configuration serveur `PAYMENT_PROCESSOR_MODE` fixe la politique par defaut. Les capacites du
processeur choisi valident ensuite `type`/`network`. Ajouter un processeur = ajouter une classe et
sa declaration de capacites, cote DiddiPay uniquement, sans changer le contrat metier.

## Ce qui n'est PAS encore vrai (limites actuelles)

A lire attentivement avant d'integrer un vrai flux de paiement reel - ne pas supposer que
"l'API existe" veut dire "l'argent part reellement" :

- **`beneficiary_destination` est obligatoire pour un vrai versement.** Sans lui (ou en
  local/test), le payout echoue proprement en `422 PAYOUT_METHOD_UNAVAILABLE` plutot que
  de simuler un succes. Un module qui n'envoie jamais ce champ n'aura jamais de payout reel
  - c'est voulu, pas un bug a contourner.
- **Seul `type=mobile_money` avec `network` dans `{mtn, orange, moov}` est reellement
  cable aujourd'hui**, via PawaPay. `wave` n'est pas disponible - ni cote compte PawaPay
  (pas encore active), ni cote integration (flux d'autorisation different, pas encore
  construit).
- **Le dispatch reussi ne garantit pas que l'argent parte.** Le processeur choisi doit
  avoir un solde reel disponible pour le pays concerne - ce solde est independant de la
  facon dont l'argent a ete collecte (une collecte carte via un autre PSP ne finance pas
  automatiquement ce solde). C'est un sujet de tresorerie operationnelle, hors du controle
  de l'appelant et de DiddiPay cote code.
- **Callback PawaPay active pour les payouts.** PawaPay appelle
  `POST /payfund/v1/webhooks/pawapay/payouts` (l'ancien chemin
  `/webhooks/pawapay/payouts` reste expose pendant la migration). DiddiPay valide le payload,
  dedupplique l'evenement, confirme le statut par `GET /v2/payouts/{payoutId}` avant de poster
  le ledger, puis emet `payout.succeeded` ou `payout.failed` vers le module proprietaire.
  La reconciliation periodique reste obligatoire comme filet de securite.
- **Callbacks PawaPay deposits et refunds.** Le nouvel orchestrateur expose aussi
  `POST /payfund/v1/webhooks/pawapay/deposits` et
  `POST /payfund/v1/webhooks/pawapay/refunds`. Le premier finalise les PaymentIntent de dépôt
  via l'inbox provider et le ledger de capture ; le second finalise le remboursement et poste
  l'écriture inverse une seule fois. Les trois URLs sont séparées afin que la signature couvre
  exactement le chemin configuré dans le dashboard PawaPay.
- En staging, un callback non signe peut rester accepte uniquement avec
  `PAWAPAY_CALLBACK_SIGNATURE_REQUIRED=false`. Avant la production, configurer l'URL exacte,
  les cles publiques PawaPay et `PAWAPAY_CALLBACK_SIGNATURE_REQUIRED=true`.
- Un `401 Signature webhook PawaPay invalide` signifie que le callback a atteint DiddiPay mais
  n'a pas passe la verification RFC 9421. Verifier en premier que « Sign all callbacks » est
  active dans le dashboard PawaPay, que `PAWAPAY_PUBLIC_KEYS_URL` vise le meme environnement
  et que chaque URL configuree est strictement identique, chemin compris. Une configuration
  provider absente renvoie `503 PROCESSOR_NOT_CONFIGURED`, pas `401`.
- **Pas de remboursement de payout** (annuler un versement deja parti) - non modelise.

## Statuts

`pending` -> `processing` -> `succeeded` | `failed`. `disputed` existe pour un futur usage
(litige post-versement), non emis aujourd'hui.

## Consulter un payout

```http
GET /payfund/v1/payouts/{payout_id}
GET /payfund/v1/payouts?business_reference=...
```

Memes regles d'isolation par `client_id` que le reste du coeur PaymentIntent.

## Notifications (`payout.*`)

DiddiPay envoie le resultat a la **meme adresse que les paiements** :
`PAYMENT_CALLBACK_TARGETS[<client_id>]`. Une seule adresse par module, pas d'adresse separee
pour les payouts. Meme enveloppe signee `{id, type, occurred_at, data}`, meme en-tete
`X-DiddiPay-Signature`, memes relances (10 essais puis `dead_letter`).

- `type` : `payout.pending`, `payout.processing`, `payout.succeeded`, `payout.failed`.
  Un evenement a la creation, puis un a chaque changement de statut. Un module peut ignorer
  `pending` / `processing` et n'agir que sur `succeeded` / `failed`.
- `data` : `payout_id`, `business_reference`, `beneficiary_reference`, `amount`, `fee`,
  `net_amount`, `currency`, `status`, `failure_reason`, `metadata`.
- Le handler doit repondre 2xx a un type qu'il ne connait pas, sinon DiddiPay relance.
- Notification perdue : relire `GET /payfund/v1/payouts?business_reference=...`.

## Telephone du beneficiaire

`beneficiary_destination.phone` au format E.164 : `+225` suivi du numero, sans espace
(`^\+[1-9]\d{7,14}$`). Le module normalise lui-meme (`0700000000` -> `+2250700000000`).
Ce controle existe derriere `PAYMENT_STRICT_PAYER_FIELDS` (ticket 227) : eteint aujourd'hui
(journalise `payment.payer_fields_missing`), il deviendra un `422 PHONE_INVALID_FORMAT`.
Envoyer du E.164 des maintenant.

## Frais

DiddiPay gere les frais de retrait (ticket 419). Les modules ne les calculent pas.

- **Retires du montant** : le module envoie `amount` (brut, ce qu'il retire au vendeur ou au
  chauffeur). DiddiPay garde `fee` et fait envoyer `net_amount = amount - fee` par le
  prestataire.
- **Regle** : `fee = max(minimum, amount x rate_bps / 10 000)`, arrondi au franc, ,5 vers le
  haut. Reglee par module dans `PAYMENT_PAYOUT_FEES` (une entree par `client_id`, plus
  `default`). Pas de regle = aucun frais. Les taux peuvent changer sans nouvelle version.
- **Connaitre les frais avant** : afficher a l'utilisateur ce que renvoie

  ```http
  GET /payfund/v1/payouts/fee-quote?amount=10000&currency=XOF
  ```

  (scope `diddipay:payouts:read`) ->
  `{"amount": 10000, "fee": 100, "net_amount": 9900, "currency": "XOF", "rate_bps": 100, "minimum": 100}`.
  Renvoyer ce `fee` dans `expected_fee` au `POST /payouts` pour etre sur de prelever ce qui a
  ete affiche (sinon `409 PAYOUT_FEE_CHANGED`, `details: {expected_fee, fee}` : reafficher).
- **Montant trop petit** : si `fee >= amount`, `422 PAYOUT_AMOUNT_BELOW_FEE`
  (`details: {amount, fee}`).
- **Retrait rate** : rien n'est preleve. Le prestataire n'envoie rien, DiddiPay n'inscrit rien ;
  le module rend `amount` entier a l'utilisateur sur `payout.failed`.
- **Replay** : un replay avec la meme `Idempotency-Key` renvoie les frais enregistres, meme si
  la regle a change depuis.
- Les frais du prestataire (PawaPay) restent factures a DiddiFree.
- Payouts crees avant le ticket 419 : `fee = 0`, `net_amount = amount`.

## Brancher un nouveau module (liste de controle)

Tout le contrat ci-dessus est le meme pour chaque module. Ce qui est propre a un module :

1. **DiddiFreeID** : un client S2S avec l'audience `diddipay` et les scopes
   `diddipay:payouts:write` et `diddipay:payouts:read` (ticket au depot DiddiFreeID).
2. **DiddiPay** (Portainer, par environnement) : le `client_id` dans
   `PAYMENT_SERVICE_CLIENT_IDS`, et une entree `PAYMENT_CALLBACK_TARGETS[<client_id>]`
   (url HTTPS + secret d'au moins 16 caracteres). Le `client_id` doit etre exactement celui du
   jeton.
3. **Le module** : `business_reference` unique et stable par retrait
   (ex. `<module>:<owner>:<id>:withdrawal:<id>`), la meme valeur en `Idempotency-Key`,
   `beneficiary_destination` complet, montant en XOF entiers.
