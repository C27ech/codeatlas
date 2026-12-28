namespace Demo;

public class Player
{
    public int Health { get; private set; } = 100;

    public void Hit(int damage)
    {
        if (damage > 0)
            Health = Rules.Remaining(Health, damage);
    }
}
