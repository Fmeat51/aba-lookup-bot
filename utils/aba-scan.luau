-- utils/aba-scan.luau
--
-- party scanner. this is separate from utils/aba-lookup.luau — run both.
-- it connects to the scan gateway and answers /scan requests by looking
-- through ReplicatedStorage.Inactive and ReplicatedStorage.Lobbies.
--
-- setup:
--   1. WS_URL   → SCAN_WS_HOST / SCAN_WS_PORT (default ws://127.0.0.1:8766/scan)
--   2. WS_TOKEN → same value as SCAN_WS_TOKEN in .env
--   3. run this in your executor. it does not replace the lookup script.
--
-- re-executing this script shuts older copies of *this* script down. it does
-- not touch the lookup script.

repeat task.wait() until game:IsLoaded()

--// config ──────────────────────────────────────────────────────────────────
local WS_URL   = "ws://127.0.0.1:8766/scan"
local WS_TOKEN = ""  -- must match SCAN_WS_TOKEN in .env

local Env = (typeof(getgenv) == "function" and getgenv()) or _G
Env.AbaScanGen = (Env.AbaScanGen or 0) + 1
local MyGen = Env.AbaScanGen

local function Outdated(): boolean
    return Env.AbaScanGen ~= MyGen
end

local ReplicatedStorage = game:GetService("ReplicatedStorage")
local HttpService = game:GetService("HttpService")

--// party search ────────────────────────────────────────────────────────────
local function FindIn(Folder, Name: string)
    if not Folder then return nil end
    for _, Party in Folder:GetChildren() do
        if Party:FindFirstChild(Name) then
            return Party
        end
    end
    return nil
end

local function GetPartyByName(Name: string)
    local Inactive = ReplicatedStorage:FindFirstChild("Inactive")
    local Lobbies = ReplicatedStorage:FindFirstChild("Lobbies")
    return FindIn(Inactive, Name) or FindIn(Lobbies, Name)
end

local function OtherPlayers(Party, Name: string)
    local Others = {}
    local Lower = string.lower(Name)
    for _, Child in Party:GetChildren() do
        if string.lower(Child.Name) ~= Lower then
            table.insert(Others, Child.Name)
        end
    end
    table.sort(Others, function(A, B)
        return string.lower(A) < string.lower(B)
    end)
    return Others
end

local function SearchPartyByName(Name: string)
    local Party = GetPartyByName(Name)
    if not Party then
        return nil
    end

    local Leader = Party:GetAttribute("LeaderName") or Name
    local Type = Party:GetAttribute("LastType") or "Unknown"
    local Parent = Party.Parent and Party.Parent.Name or "Unknown"
    local Others = OtherPlayers(Party, Name)
    print(("[aba-scan] %s -> leader=%s type=%s party=%s parent=%s others=%s")
        :format(Name, tostring(Leader), tostring(Type), Party.Name, Parent, table.concat(Others, ", ")))

    return {
        user = Name,
        found = true,
        leader = tostring(Leader),
        type = tostring(Type),
        party = Party.Name,
        parent = Parent,
        others = Others,
    }
end

--// websocket bridge ────────────────────────────────────────────────────────
local Socket = nil

local function SendRaw(Json)
    local Sock = Socket
    if not Sock then
        warn("[aba-scan] send failed: not connected")
        return
    end
    local Ok, Err = pcall(function()
        Sock:Send(Json)
    end)
    if not Ok then
        warn("[aba-scan] send failed: " .. tostring(Err))
    end
end

local function Send(Payload)
    local Ok, Json = pcall(function()
        return HttpService:JSONEncode(Payload)
    end)
    if not Ok then
        warn("[aba-scan] encode failed: " .. tostring(Json))
        return
    end
    SendRaw(Json)
end

local function ScanUsers(Id, Users)
    local Results = {}
    for _, Name in ipairs(Users) do
        if type(Name) == "string" and Name ~= "" then
            local Ok, Hit = pcall(SearchPartyByName, Name)
            if Ok and type(Hit) == "table" then
                table.insert(Results, Hit)
            else
                if not Ok then
                    warn("[aba-scan] " .. Name .. " failed: " .. tostring(Hit))
                end
                table.insert(Results, { user = Name, found = false })
            end
        end
    end
    Send({ action = "scan_result", id = Id, status = "ok", results = Results })
end

local function OnMessage(Message)
    local Ok, Decoded = pcall(function()
        return HttpService:JSONDecode(Message)
    end)
    if not Ok or type(Decoded) ~= "table" then return end

    if Decoded.action == "ping" then
        Send({ action = "pong" })
        return
    end

    if Decoded.action == "scan" and type(Decoded.id) == "number" and type(Decoded.users) == "table" then
        -- don't block the socket callback; the search itself is instant
        task.spawn(ScanUsers, Decoded.id, Decoded.users)
    end
end

local function NextWait(LivedFor: number, Attempts: number): (number, number)
    if LivedFor >= 30 then
        return 5, 0
    end
    return math.min(5 * 2 ^ Attempts, 60), Attempts + 1
end

task.spawn(function()
    local Attempts = 0

    while not Outdated() do
        local Closed = false
        local ConnectedAt = os.clock()

        local Ok, Sock = pcall(function()
            return WebSocket.connect(WS_URL)
        end)

        if Ok and Sock then
            Socket = Sock
            print("[aba-scan] connected to " .. WS_URL)

            Sock.OnMessage:Connect(OnMessage)
            Sock.OnClose:Connect(function()
                if Closed then return end
                Closed = true
                if Socket == Sock then
                    Socket = nil
                end
                if Outdated() then return end
                warn(string.format("[aba-scan] disconnected after %.1fs", os.clock() - ConnectedAt))
            end)

            Send({ action = "hello", token = WS_TOKEN })

            local LastMessage = os.clock()
            Sock.OnMessage:Connect(function()
                LastMessage = os.clock()
            end)

            while not Closed and not Outdated() do
                task.wait(0.5)
                if os.clock() - LastMessage > 90 then
                    pcall(function()
                        Sock:Close()
                    end)
                    break
                end
            end

            if Outdated() then
                pcall(function()
                    Sock:Close()
                end)
            end
        else
            warn("[aba-scan] connect failed")
        end

        if Outdated() then break end

        local Wait
        Wait, Attempts = NextWait(os.clock() - ConnectedAt, Attempts)
        task.wait(Wait)
    end

    warn("[aba-scan] stopped")
end)
