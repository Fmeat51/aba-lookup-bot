-- utils/aba-lookup.luau
--
-- aba lookup bridge
-- run this in your roblox client. it connects to the bot's websocket
-- gateway and answers /aba-lookup requests with in-game data.
--
-- setup:
--   1. WS_URL   → your bot's gateway url (ABA_WS_HOST / ABA_WS_PORT in .env)
--   2. WS_TOKEN → same value as ABA_WS_TOKEN in .env
--   3. run the script — it reconnects on its own, runs lookups one at a
--      time (the game can't handle parallel searches) and kills older
--      copies of itself when re-executed
--
-- if the socket keeps flapping:
--   • "disconnected after 0.0s" every time → the server is closing you;
--     check the bot log for "rejecting client with bad token" (token
--     mismatch) or "displacing previous client" (more than one copy alive)
--   • nothing in the bot log at all → the connection never reaches the bot
--     (wrong url/port, bot not running)
--
-- note: if ws:// to localhost doesn't connect from your executor, expose the
-- bot's gateway over wss (e.g. a cloudflared tunnel) and use that url here.

repeat task.wait() until game:IsLoaded()

--// config ──────────────────────────────────────────────────────────────────
local WS_URL   = "ws://127.0.0.1:8765/aba"
local WS_TOKEN = ""  -- must match ABA_WS_TOKEN in .env

-- results bigger than this are split into chunks the gateway reassembles
-- (a single ~180KB send gets dropped/fails on most websocket impls)
local CHUNK_SIZE = 4096

-- re-executing this script shuts older copies down: every copy watches a
-- shared generation counter and exits (closing its socket) when superseded
local Env = (typeof(getgenv) == "function" and getgenv()) or _G
Env.AbaLookupGen = (Env.AbaLookupGen or 0) + 1
local MyGen = Env.AbaLookupGen

local function Outdated(): boolean
    return Env.AbaLookupGen ~= MyGen
end

local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")
local HttpService = game:GetService("HttpService")

local Player = Players.LocalPlayer
local PlayerGui = Player:WaitForChild("PlayerGui")
local InputEvent = ReplicatedStorage:WaitForChild("Input")

--// game lookup (unchanged) ─────────────────────────────────────────────────
local function Lookup(Name: string): {} | "Timeout" | nil
    if not Name then return end

    local Username = tonumber(Name) or Players:GetUserIdFromNameAsync(Name)
    local Result = Instance.new("BindableEvent")

    local FinalData = nil
    local Finished = false
    local GetInfoConnection
    local UIConnection

    local function Finish(Data)
        if Finished then return end

        Finished = true
        FinalData = Data

        if GetInfoConnection then
            GetInfoConnection:Disconnect()
        end

        if UIConnection then
            UIConnection:Disconnect()
        end

        Result:Fire()
    end

    UIConnection = PlayerGui.ChildAdded:Connect(function(Child)
        if Child.Name ~= "HistoryShow" then return end

        print("HistoryShow")

        local Script = Child:WaitForChild("LocalHistory")
        Script.Enabled = false

        local GetInfoEvent = Child:WaitForChild("GetInfo")

        print("GetInfo")

        GetInfoConnection = GetInfoEvent.OnClientEvent:Connect(function(InfoPlayer, Data)
            print("Received:", InfoPlayer.Name, Username)

            if InfoPlayer.Name ~= Name and InfoPlayer.UserId ~= Username then return end

            Finish(Data)
        end)
    end)

    InputEvent:FireServer("SearchForUser", Name)

    task.delay(60, function()
        if not Finished then
            warn("Timed out")
            Finish("Timeout")
        end
    end)

    Result.Event:Wait()
    Result:Destroy()

    return FinalData
end

--// websocket bridge ────────────────────────────────────────────────────────
local Socket = nil
local Queue = {}

local function SendRaw(Json)
    local Sock = Socket
    if not Sock then
        warn("[aba-lookup] send failed: not connected")
        return
    end
    local Ok, Err = pcall(function()
        Sock:Send(Json)
    end)
    if not Ok then
        warn("[aba-lookup] send failed: " .. tostring(Err))
    end
end

local function Send(Payload)
    local Ok, Json = pcall(function()
        return HttpService:JSONEncode(Payload)
    end)
    if not Ok then
        warn("[aba-lookup] encode failed: " .. tostring(Json))
        return
    end
    SendRaw(Json)
end

-- split points that never cut a multi-byte utf-8 sequence in half
local function ChunkOffsets(Json)
    local Offsets = {}
    local Offset = 1
    while Offset <= #Json do
        local Last = math.min(Offset + CHUNK_SIZE - 1, #Json)
        while Last < #Json do
            local Byte = string.byte(Json, Last)
            if Byte >= 128 and Byte < 192 then
                Last -= 1
            else
                break
            end
        end
        table.insert(Offsets, Last)
        Offset = Last + 1
    end
    return Offsets
end

-- big results exceed the client's websocket send limit as a single message,
-- so they are sent as numbered chunks the gateway reassembles
local function SendResult(Id, Status, Data, Error)
    local Payload = { action = "result", id = Id, status = Status }
    if Data ~= nil then Payload.data = Data end
    if Error ~= nil then Payload.error = Error end

    local Ok, Json = pcall(function()
        return HttpService:JSONEncode(Payload)
    end)
    if not Ok then
        Send({ action = "result", id = Id, status = "error", error = "failed to encode result" })
        return
    end

    if #Json <= CHUNK_SIZE then
        print("[aba-lookup] sending result " .. Id .. " (" .. #Json .. " bytes)")
        SendRaw(Json)
        return
    end

    local Offsets = ChunkOffsets(Json)
    print("[aba-lookup] sending result " .. Id .. " (" .. #Json .. " bytes in " .. #Offsets .. " chunks)")
    Send({ action = "result_start", id = Id, total = #Offsets })
    local Offset = 1
    for Index, Last in ipairs(Offsets) do
        Send({
            action = "result_chunk",
            id = Id,
            index = Index - 1,
            data = string.sub(Json, Offset, Last),
        })
        Offset = Last + 1
    end
    Send({ action = "result_end", id = Id })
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

    if Decoded.action == "lookup" and type(Decoded.id) == "number" and type(Decoded.user) == "string" then
        table.insert(Queue, { Id = Decoded.id, User = Decoded.user })
    end
end

-- one lookup at a time — the game ui can't handle parallel searches
task.spawn(function()
    while not Outdated() do
        local Job = Queue[1]
        if Job then
            table.remove(Queue, 1)

            local Ok, Result = pcall(Lookup, Job.User)
            if not Ok then
                SendResult(Job.Id, "error", nil, tostring(Result))
            elseif Result == "Timeout" then
                SendResult(Job.Id, "timeout", nil, nil)
            elseif Result == nil then
                SendResult(Job.Id, "error", nil, "empty result")
            else
                SendResult(Job.Id, "ok", Result, nil)
            end
        end
        task.wait(0.1)
    end
end)

-- reconnect policy: connections that die quickly back off exponentially so
-- flapping can't turn into a reconnect storm; a healthy (30s+) connection
-- resets the backoff
local function NextWait(LivedFor: number, Attempts: number): (number, number)
    if LivedFor >= 30 then
        return 5, 0
    end
    return math.min(5 * 2 ^ Attempts, 60), Attempts + 1
end

-- keep the connection alive forever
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
            print("[aba-lookup] connected to " .. WS_URL)

            Sock.OnMessage:Connect(OnMessage)
            Sock.OnClose:Connect(function()
                if Closed then return end
                Closed = true
                if Socket == Sock then
                    Socket = nil
                end
                if Outdated() then return end
                warn(string.format(
                    "[aba-lookup] disconnected after %.1fs",
                    os.clock() - ConnectedAt
                ))
            end)

            Send({ action = "hello", token = WS_TOKEN })

            local LastMessage = os.clock()
            Sock.OnMessage:Connect(function()
                LastMessage = os.clock()
            end)

            while not Closed and not Outdated() do
                task.wait(0.5)
                -- no server traffic for 90s → force a reconnect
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
            warn("[aba-lookup] connect failed")
        end

        if Outdated() then break end

        local Wait
        Wait, Attempts = NextWait(os.clock() - ConnectedAt, Attempts)
        task.wait(Wait)
    end

    warn("[aba-lookup] stopped")
end)
