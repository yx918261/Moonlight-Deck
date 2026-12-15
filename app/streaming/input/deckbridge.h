#pragma once

#include <QHostAddress>
#include <QString>
#include <QUdpSocket>

#include <stdint.h>

class DeckBridgeClient
{
public:
    enum class OverrideMode {
        Auto,
        LockedDesktop,
        LockedGame,
    };

    DeckBridgeClient();
    ~DeckBridgeClient();

    void start(const QString& hostAddress, quint16 port = 47995);
    void stop();

    // Polls incoming UDP state packets and sends periodic hello heartbeats.
    // Returns true if effective isDesktopModeActive() changed.
    bool poll(uint32_t nowTicks);

    void sendAction(const char* action);

    OverrideMode cycleOverrideMode();
    OverrideMode overrideMode() const { return m_OverrideMode; }

    bool isConnected() const { return m_Connected; }
    bool isHostDesktopMode() const { return m_HostDesktopMode; }
    bool isHostPrivacyActive() const { return m_HostPrivacyActive; }
    bool isDesktopModeActive() const;

private:
    void sendJson(const QByteArray& payload);

    QUdpSocket m_Socket;
    QHostAddress m_HostAddress;
    quint16 m_Port;
    bool m_Active;
    bool m_Connected;
    bool m_HostDesktopMode;
    bool m_HostPrivacyActive;
    OverrideMode m_OverrideMode;
    uint32_t m_LastHelloTicks;
    uint32_t m_LastRxTicks;
};
