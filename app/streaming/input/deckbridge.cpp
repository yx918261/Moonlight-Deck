#include "deckbridge.h"

#include "SDL_compat.h"

#include <QByteArray>
#include <QHostInfo>
#include <QJsonDocument>
#include <QJsonObject>
#include <QList>
#include <QNetworkDatagram>
#include <QtGlobal>

DeckBridgeClient::DeckBridgeClient()
    : m_Port(47995),
      m_Active(false),
      m_Connected(false),
      m_HostDesktopMode(false),
      m_HostPrivacyActive(false),
      m_OverrideMode(OverrideMode::Auto),
      m_LastHelloTicks(0),
      m_LastRxTicks(0)
{
}

DeckBridgeClient::~DeckBridgeClient()
{
    stop();
}

void DeckBridgeClient::start(const QString& hostAddress, quint16 port)
{
    stop();

    QString envPort = qEnvironmentVariable("DECKBRIDGE_PORT");
    if (!envPort.isEmpty()) {
        bool ok = false;
        quint16 parsed = envPort.toUShort(&ok);
        if (ok && parsed > 0) {
            port = parsed;
        }
    }

    QString cleanHost = hostAddress.trimmed();
    if (cleanHost.startsWith(QLatin1Char('[')) && cleanHost.endsWith(QLatin1Char(']'))) {
        cleanHost = cleanHost.mid(1, cleanHost.size() - 2);
    }

    QHostAddress resolved;
    if (!resolved.setAddress(cleanHost)) {
        QHostInfo info = QHostInfo::fromName(cleanHost);
        const QList<QHostAddress> addrs = info.addresses();
        for (const QHostAddress& addr : addrs) {
            if (addr.protocol() == QAbstractSocket::IPv4Protocol) {
                resolved = addr;
                break;
            }
        }
        if (resolved.isNull() && !addrs.isEmpty()) {
            resolved = addrs.first();
        }
    }

    if (resolved.isNull()) {
        SDL_LogWarn(SDL_LOG_CATEGORY_APPLICATION,
                    "DeckBridge: Failed to resolve host address '%s'",
                    hostAddress.toUtf8().constData());
        return;
    }

    m_HostAddress = resolved;
    m_Port = port;

    QHostAddress bindAddr = (m_HostAddress.protocol() == QAbstractSocket::IPv6Protocol)
                                ? QHostAddress::AnyIPv6
                                : QHostAddress::AnyIPv4;
    if (!m_Socket.bind(bindAddr, 0)) {
        SDL_LogWarn(SDL_LOG_CATEGORY_APPLICATION,
                    "DeckBridge: Failed to bind UDP socket: %s",
                    m_Socket.errorString().toUtf8().constData());
        return;
    }

    m_Active = true;
    m_Connected = false;
    m_HostDesktopMode = false;
    m_HostPrivacyActive = false;
    m_LastHelloTicks = 0;
    m_LastRxTicks = 0;

    SDL_LogInfo(SDL_LOG_CATEGORY_APPLICATION,
                "DeckBridge: Connected client target %s:%u",
                m_HostAddress.toString().toUtf8().constData(),
                (unsigned)m_Port);

    // Send immediate handshake
    sendJson(QByteArrayLiteral("{\"type\":\"hello\"}"));
    m_LastHelloTicks = SDL_GetTicks();
}

void DeckBridgeClient::stop()
{
    if (m_Active) {
        sendJson(QByteArrayLiteral("{\"type\":\"bye\"}"));
        sendJson(QByteArrayLiteral("{\"type\":\"bye\"}"));
        m_Socket.close();
        m_Active = false;
        m_Connected = false;
        m_HostDesktopMode = false;
        m_HostPrivacyActive = false;
    }
}

void DeckBridgeClient::sendJson(const QByteArray& payload)
{
    if (!m_Active) {
        return;
    }
    m_Socket.writeDatagram(payload, m_HostAddress, m_Port);
}

void DeckBridgeClient::sendAction(const char* action)
{
    if (!m_Active || action == nullptr) {
        return;
    }
    QJsonObject obj;
    obj.insert(QStringLiteral("type"), QStringLiteral("action"));
    obj.insert(QStringLiteral("action"), QString::fromUtf8(action));
    sendJson(QJsonDocument(obj).toJson(QJsonDocument::Compact));
}

bool DeckBridgeClient::isDesktopModeActive() const
{
    switch (m_OverrideMode) {
    case OverrideMode::LockedDesktop:
        return true;
    case OverrideMode::LockedGame:
        return false;
    case OverrideMode::Auto:
    default:
        return m_Connected && m_HostDesktopMode;
    }
}

DeckBridgeClient::OverrideMode DeckBridgeClient::cycleOverrideMode()
{
    switch (m_OverrideMode) {
    case OverrideMode::Auto:
        m_OverrideMode = OverrideMode::LockedDesktop;
        break;
    case OverrideMode::LockedDesktop:
        m_OverrideMode = OverrideMode::LockedGame;
        break;
    case OverrideMode::LockedGame:
    default:
        m_OverrideMode = OverrideMode::Auto;
        break;
    }
    return m_OverrideMode;
}

bool DeckBridgeClient::poll(uint32_t nowTicks)
{
    if (!m_Active) {
        return false;
    }

    bool prevEffective = isDesktopModeActive();

    // Periodic hello keepalive every 1000ms
    if (m_LastHelloTicks == 0 || SDL_TICKS_PASSED(nowTicks, m_LastHelloTicks + 1000)) {
        sendJson(QByteArrayLiteral("{\"type\":\"hello\"}"));
        m_LastHelloTicks = nowTicks;
    }

    // Drain all pending datagrams
    while (m_Socket.hasPendingDatagrams()) {
        QNetworkDatagram datagram = m_Socket.receiveDatagram();
        if (!datagram.isValid()) {
            break;
        }
        if (!datagram.senderAddress().isEqual(m_HostAddress, QHostAddress::TolerantConversion) ||
            datagram.senderPort() != m_Port) {
            continue;
        }
        QJsonParseError parseErr;
        QJsonDocument doc = QJsonDocument::fromJson(datagram.data(), &parseErr);
        if (parseErr.error != QJsonParseError::NoError || !doc.isObject()) {
            continue;
        }
        QJsonObject obj = doc.object();
        if (obj.value(QStringLiteral("type")).toString() == QStringLiteral("state")) {
            m_Connected = true;
            m_LastRxTicks = nowTicks;
            m_HostDesktopMode = (obj.value(QStringLiteral("mode")).toString() == QStringLiteral("desktop"));
            m_HostPrivacyActive = obj.value(QStringLiteral("privacy")).toBool(false);
        }
    }

    // Drop connected status if host hasn't replied in 4 seconds
    if (m_Connected && SDL_TICKS_PASSED(nowTicks, m_LastRxTicks + 4000)) {
        m_Connected = false;
        m_HostDesktopMode = false;
    }

    return isDesktopModeActive() != prevEffective;
}
