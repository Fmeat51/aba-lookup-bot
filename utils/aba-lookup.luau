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

--// game lookup ─────────────────────────────────────────────────────────────
-- how long to wait for the game to answer a search. keep this below the bot's
-- timeout (75s in cogs/aba.py) so the client always answers first.
local LOOKUP_TIMEOUT = 60

local function Lookup(Name: string): {} | "Timeout" | nil
    if not Name or Name == "" then return end

    -- resolve once and compare against the user id: matching on the name alone
    -- breaks when the casing differs or the bot sends a numeric id
    local UserId = tonumber(Name) or Players:GetUserIdFromNameAsync(Name)
    local Username = Players:GetNameFromUserIdAsync(UserId)
    print(("[aba-lookup] lookup %q -> %s (%d)"):format(Name, Username, UserId))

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

    local function AttachHistory(Child)
        if Child.Name ~= "HistoryShow" then return end
        print("[aba-lookup] HistoryShow found")

        local Script = Child:FindFirstChild("LocalHistory")
        if Script and Script:IsA("LocalScript") then
            Script.Enabled = false
        end

        local GetInfoEvent = Child:FindFirstChild("GetInfo")
        if not GetInfoEvent then
            GetInfoEvent = Child:WaitForChild("GetInfo", 5)
        end
        if not GetInfoEvent then
            warn("[aba-lookup] HistoryShow has no GetInfo event")
            return
        end

        print("[aba-lookup] hooked GetInfo")
        if GetInfoConnection then
            GetInfoConnection:Disconnect()
        end
        GetInfoConnection = GetInfoEvent.OnClientEvent:Connect(function(InfoPlayer, Data)
            -- normally a Player instance, but tolerate an id/name being sent
            local GotId = nil
            local GotName = nil
            if typeof(InfoPlayer) == "Instance" then
                GotId = InfoPlayer:IsA("Player") and InfoPlayer.UserId or nil
                GotName = InfoPlayer.Name
            elseif type(InfoPlayer) == "number" then
                GotId = InfoPlayer
            else
                GotName = tostring(InfoPlayer)
            end

            print(("[aba-lookup] GetInfo: name=%s id=%s (want %s/%d)")
                :format(tostring(GotName), tostring(GotId), Username, UserId))

            if GotId ~= UserId and GotName ~= Username then
                return
            end

            print("[aba-lookup] match, finishing")
            Finish(Data)
        end)
    end

    UIConnection = PlayerGui.ChildAdded:Connect(AttachHistory)
    -- the history ui may already exist from an earlier search; ChildAdded
    -- would never fire for it, which used to cause endless timeouts
    local Existing = PlayerGui:FindFirstChild("HistoryShow")
    if Existing then
        AttachHistory(Existing)
    end

    print("[aba-lookup] firing SearchForUser " .. Username)
    InputEvent:FireServer("SearchForUser", Username)

    task.delay(LOOKUP_TIMEOUT, function()
        if not Finished then
            warn("[aba-lookup] timed out waiting for GetInfo")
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
local Cancelled = {}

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
        print(("[aba-lookup] job %d queued: %s"):format(Decoded.id, Decoded.user))
        table.insert(Queue, { Id = Decoded.id, User = Decoded.user })
        return
    end

    -- the bot gave up waiting; drop the job if it hasn't started yet and
    -- suppress the result if it is already running
    if Decoded.action == "cancel" and type(Decoded.id) == "number" then
        for Index = #Queue, 1, -1 do
            if Queue[Index].Id == Decoded.id then
                table.remove(Queue, Index)
            end
        end
        Cancelled[Decoded.id] = true
        print(("[aba-lookup] job %d cancelled"):format(Decoded.id))
    end
end

-- one lookup at a time — the game ui can't handle parallel searches
task.spawn(function()
    while not Outdated() do
        local Job = Queue[1]
        if Job then
            table.remove(Queue, 1)

            local Ok, Result = pcall(Lookup, Job.User)
            if Cancelled[Job.Id] then
                print(("[aba-lookup] job %d finished after being cancelled"):format(Job.Id))
            elseif not Ok then
                SendResult(Job.Id, "error", nil, tostring(Result))
            elseif Result == "Timeout" then
                SendResult(Job.Id, "timeout", nil, nil)
            elseif Result == nil then
                SendResult(Job.Id, "error", nil, "empty result")
            else
                SendResult(Job.Id, "ok", Result, nil)
            end
            Cancelled[Job.Id] = nil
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
                -- jobs from the old connection can no longer be answered
                Queue = {}
                Cancelled = {}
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
